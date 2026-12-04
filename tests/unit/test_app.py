"""The assembled app: read-only settings, exactly one Access gate, one-time setup, and errors that reach logging."""

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from support_app import install_app_root
from support_cf_access import StubJWKClient, make_token

from catalog_explorer import app as app_module
from catalog_explorer.access import AccessGate, AccessVerifier

AUTH = {"Cf-Access-Jwt-Assertion": make_token()}
INCOMPLETE = "Cloudflare Access config is incomplete; refusing every request except GET /healthz"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    install_app_root(tmp_path, monkeypatch, via="CATALOG_EXPLORER_ROOT", version="2026-12-01T01:35:50Z")
    app_module.gate_settings.cache_clear()
    yield tmp_path
    app_module.gate_settings.cache_clear()


def client(asgi: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="https://catalog.wxyc.org")


def test_settings_keep_responses_small_and_queries_cheap() -> None:
    assert app_module.SETTINGS["sql_time_limit_ms"] == 15000
    assert app_module.SETTINGS["max_returned_rows"] == 2000
    assert app_module.SETTINGS["allow_download"] is False
    assert app_module.SETTINGS["allow_csv_stream"] is False


def test_catalog_is_attached_immutable(root: Path) -> None:
    ds = app_module.build_datasette(root)
    assert ds.databases["library"].is_mutable is False


def count_gates(asgi: Any) -> int:
    """Walk the wrapper chain the app builds and count AccessGate layers."""
    gates, node, seen = 0, asgi, 0
    while node is not None and seen < 20:
        if isinstance(node, AccessGate):
            gates += 1
        node = getattr(node, "_app", None)
        seen += 1
    return gates


def test_the_app_is_gated_exactly_once(root: Path) -> None:
    assert count_gates(app_module.create_app()) == 1


async def test_no_catalog_explorer_plugin_is_loaded(root: Path) -> None:
    async with client(app_module.create_app()) as c:
        response = await c.get("/-/plugins.json", headers=AUTH)
    assert response.status_code == 200
    assert all("catalog" not in plugin["name"] for plugin in response.json())


async def test_healthz_reports_the_bundled_version(root: Path) -> None:
    async with client(app_module.create_app()) as c:
        response = await c.get("/healthz")
    assert response.json() == {
        "ok": True,
        "library_version": "2026-12-01T01:35:50Z",
        "flowsheet_version": "unknown",
        "commit": "unknown",
    }


def test_root_prefers_explicit_override_then_lambda_task_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CATALOG_EXPLORER_ROOT", raising=False)
    monkeypatch.setenv("LAMBDA_TASK_ROOT", str(tmp_path))
    assert app_module.resolve_root() == tmp_path
    monkeypatch.setenv("CATALOG_EXPLORER_ROOT", "/elsewhere")
    assert app_module.resolve_root() == Path("/elsewhere")


def test_setup_happens_once_however_often_the_app_is_built(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"logging": 0}
    monkeypatch.setattr(app_module, "_init_logging", lambda: calls.__setitem__("logging", calls["logging"] + 1))
    app_module.gate_settings.cache_clear()
    app_module.create_app()
    app_module.create_app()
    assert calls == {"logging": 1}


def test_incomplete_config_is_reported_once(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("CF_ACCESS_AUD")
    app_module.gate_settings.cache_clear()
    with caplog.at_level(logging.ERROR):
        app_module.create_app()
        app_module.create_app()
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [INCOMPLETE]


async def test_a_server_error_is_logged_once_without_the_query_string(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b"boom"})

    wrapped = app_module.ServerErrorLogger(failing)
    with caplog.at_level(logging.ERROR, logger="catalog_explorer.app"):
        async with client(wrapped) as c:
            response = await c.get("/library.json?sql=select+secret")
    assert response.status_code == 500
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == ["server error 500 on GET /library.json"]


@pytest.mark.parametrize("started", [False, True], ids=["before-response", "mid-response"])
async def test_an_exception_from_the_app_is_logged_once_and_answered(
    caplog: pytest.LogCaptureFixture, started: bool
) -> None:
    # Answered here rather than re-raised, so no outer layer (uvicorn, Mangum) logs the same failure again.
    async def raising(scope: Any, receive: Any, send: Any) -> None:
        if started:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("boom")

    async def receive() -> Any:
        return {}

    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    wrapped = app_module.ServerErrorLogger(raising)
    with caplog.at_level(logging.ERROR, logger="catalog_explorer.app"):
        await wrapped({"type": "http", "method": "GET", "path": "/library"}, receive, send)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == ["unhandled exception on GET /library"]
    statuses = [m["status"] for m in sent if m["type"] == "http.response.start"]
    assert statuses == ([200] if started else [500])
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert bodies and not bodies[-1].get("more_body", False)


async def test_a_bad_query_is_the_djs_error_not_ours(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with client(app_module.create_app()) as c:
        with caplog.at_level(logging.ERROR, logger="catalog_explorer.app"):
            response = await c.get("/library.json", params={"sql": "select * from no_such_table"}, headers=AUTH)
    assert response.status_code == 400
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


def test_on_lambda_the_runtime_root_handler_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    root_logger = logging.getLogger()
    saved = root_logger.handlers[:]
    try:
        root_logger.handlers = [logging.StreamHandler(), logging.StreamHandler()]
        monkeypatch.setenv("LAMBDA_TASK_ROOT", "/var/task")
        app_module.drop_runtime_log_handlers()
        assert root_logger.handlers == []
        monkeypatch.delenv("LAMBDA_TASK_ROOT")
        root_logger.handlers = [logging.StreamHandler()]
        app_module.drop_runtime_log_handlers()
        assert len(root_logger.handlers) == 1
    finally:
        root_logger.handlers = saved


async def test_an_unreachable_certs_endpoint_is_reported_once(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The gate logs its own 503; logging it again would spend the second of the environment's two PostHog events.
    monkeypatch.setattr(
        app_module, "make_verifier", lambda config: AccessVerifier(config, jwks_client=StubJWKClient(fail=True))
    )
    app_module.gate_settings.cache_clear()
    with caplog.at_level(logging.ERROR):
        async with client(app_module.create_app()) as c:
            response = await c.get("/library", headers=AUTH)
    assert response.status_code == 503
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_precomputed_inspection_data_is_used_when_bundled(root: Path) -> None:
    # The bundle ships `datasette inspect` output, so a cold start neither hashes the file nor counts its tables.
    inspect = {"library": {"hash": "abc123", "size": 42, "file": "library.db", "tables": {"library": {"count": 64433}}}}
    (root / "inspect-data.json").write_text(json.dumps(inspect))
    ds = app_module.build_datasette(root)
    assert ds.databases["library"].hash == "abc123"
    assert ds.databases["library"].cached_table_counts == {"library": 64433}


def test_without_inspection_data_datasette_computes_it(root: Path) -> None:
    assert app_module.build_datasette(root).inspect_data is None


async def test_healthz_reports_the_deployed_commit(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The deploy workflow compares this with main's head, before deploying and while waiting for the new code.
    monkeypatch.setenv("DEPLOYED_COMMIT", "0123456789abcdef0123456789abcdef01234567")
    async with client(app_module.create_app()) as c:
        response = await c.get("/healthz")
    assert response.json()["commit"] == "0123456789abcdef0123456789abcdef01234567"


async def test_static_files_are_cached_by_the_browser(root: Path) -> None:
    # Each one would otherwise be its own Lambda invocation on every page view. They change only with a deploy.
    async with client(app_module.create_app()) as c:
        response = await c.get("/-/static/app.css", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, max-age=86400"


async def test_pages_are_not_marked_cacheable(root: Path) -> None:
    async with client(app_module.create_app()) as c:
        response = await c.get("/library", headers=AUTH)
    assert response.headers.get("cache-control") != "private, max-age=86400"
