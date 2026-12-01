"""Real Datasette with the installed plugin: the gate wraps every route and the catalog stays read-only."""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from datasette.app import Datasette
from support_cf_access import AUD, SALT, TEAM, StubJWKClient, make_token
from tests_fixtures import make_library_db

from catalog_explorer import plugin
from catalog_explorer.access import AccessVerifier


@pytest.fixture
def datasette(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Datasette]:
    db = make_library_db(tmp_path / "library.db", rows=3)
    (tmp_path / "library.version").write_text("2026-12-01T01:35:50Z")
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("CF_ACCESS_AUD", AUD)
    monkeypatch.setenv("QUERY_LOG_SALT", SALT.decode())
    monkeypatch.setenv("LIBRARY_VERSION_FILE", str(tmp_path / "library.version"))
    monkeypatch.setattr(plugin, "make_verifier", lambda config: AccessVerifier(config, jwks_client=StubJWKClient()))
    plugin.gate_settings.cache_clear()
    yield Datasette(immutables=[str(db)], settings={"sql_time_limit_ms": 3000})


def client(ds: Datasette) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=ds.app()), base_url="https://catalog.wxyc.org")


AUTH = {"Cf-Access-Jwt-Assertion": make_token()}


async def test_plugin_is_installed(datasette: Datasette) -> None:
    async with client(datasette) as c:
        response = await c.get("/-/plugins.json", headers=AUTH)
    assert "catalog-explorer" in {p["name"] for p in response.json()}


@pytest.mark.parametrize("path", ["/", "/library", "/library/library.json", "/-/plugins.json", "/library.db"])
async def test_every_route_is_gated(datasette: Datasette, path: str) -> None:
    async with client(datasette) as c:
        response = await c.get(path)
    assert response.status_code == 403


async def test_authorized_dj_can_query_the_catalog(datasette: Datasette) -> None:
    async with client(datasette) as c:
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
async def test_writes_are_refused(datasette: Datasette, sql: str) -> None:
    async with client(datasette) as c:
        response = await c.get("/library.json", params={"sql": sql}, headers=AUTH)
        count = await c.get(
            "/library.json", params={"sql": "select count(*) as n from library", "_shape": "array"}, headers=AUTH
        )
    assert response.status_code == 400
    assert count.json() == [{"n": 3}]


async def test_healthz_reports_the_served_version(datasette: Datasette) -> None:
    async with client(datasette) as c:
        response = await c.get("/healthz")
    assert response.json() == {"ok": True, "library_version": "2026-12-01T01:35:50Z"}
