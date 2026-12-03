"""The real served app over a small catalog: the gate wraps every route and the catalog stays read-only."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from support_cf_access import AUD, SALT, TEAM, StubJWKClient, make_token
from tests_fixtures import make_library_db

from catalog_explorer import app as app_module
from catalog_explorer.access import AccessVerifier


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    make_library_db(tmp_path / "library.db", rows=3)
    (tmp_path / "library.version").write_text("2026-12-01T01:35:50Z")
    (tmp_path / "metadata.yaml").write_text((Path(__file__).parents[2] / "metadata.yaml").read_text())
    monkeypatch.setenv("CATALOG_EXPLORER_ROOT", str(tmp_path))
    monkeypatch.delenv("LAMBDA_TASK_ROOT", raising=False)
    monkeypatch.setattr(app_module, "_init_logging", lambda: None)
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("CF_ACCESS_AUD", AUD)
    monkeypatch.setenv("QUERY_LOG_SALT", SALT.decode())
    monkeypatch.setattr(app_module, "make_verifier", lambda config: AccessVerifier(config, jwks_client=StubJWKClient()))
    app_module.gate_settings.cache_clear()
    yield app_module.create_app()
    app_module.gate_settings.cache_clear()


def client(asgi: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="https://catalog.wxyc.org")


AUTH = {"Cf-Access-Jwt-Assertion": make_token()}


@pytest.mark.parametrize(
    ("path", "status"),
    [("/library.db", 403), ("/library/library.csv?_stream=on", 400)],
    ids=["database-download", "csv-stream"],
)
async def test_whole_catalog_exports_are_refused(served: Any, path: str, status: int) -> None:
    async with client(served) as c:
        response = await c.get(path, headers=AUTH)
    assert response.status_code == status


@pytest.mark.parametrize("path", ["/", "/library", "/library/library.json", "/-/plugins.json", "/library.db"])
async def test_every_route_is_gated(served: Any, path: str) -> None:
    async with client(served) as c:
        response = await c.get(path)
    assert response.status_code == 403


async def test_authorized_dj_can_query_the_catalog(served: Any) -> None:
    async with client(served) as c:
        response = await c.get(
            "/library.json",
            params={"sql": "select artist from library where title = 'DOGA'", "_shape": "array"},
            headers=AUTH,
        )
    assert response.status_code == 200
    assert response.json() == [{"artist": "Juana Molina"}]


@pytest.mark.parametrize(
    "sql",
    [
        "delete from library",
        "insert into library (artist) values ('x')",
        "drop table library",
        "pragma writable_schema=1",
    ],
)
async def test_writes_are_refused(served: Any, sql: str) -> None:
    async with client(served) as c:
        response = await c.get("/library.json", params={"sql": sql}, headers=AUTH)
        count = await c.get(
            "/library.json", params={"sql": "select count(*) as n from library", "_shape": "array"}, headers=AUTH
        )
    assert response.status_code == 400
    assert count.json() == [{"n": 3}]


async def test_healthz_reports_the_served_version(served: Any) -> None:
    async with client(served) as c:
        response = await c.get("/healthz")
    assert response.json() == {
        "ok": True,
        "library_version": "2026-12-01T01:35:50Z",
        "flowsheet_version": "unknown",
        "commit": "unknown",
    }
