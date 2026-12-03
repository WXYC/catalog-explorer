"""The Cloudflare Access origin check: every request needs a valid Access assertion, except the healthcheck."""

import logging
import time
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

import httpx
import pytest
from support_cf_access import AUD, EMAIL, OTHER_KEY, SALT, TEAM, StubJWKClient, make_token

from catalog_explorer.access import AccessConfig, AccessGate, AccessVerifier, actor_hash

CONFIG = AccessConfig(team_domain=TEAM, audience=AUD, log_salt=SALT)


async def inner_app(
    scope: MutableMapping[str, Any],
    receive: Callable[[], Awaitable[Any]],
    send: Callable[[Any], Awaitable[None]],
) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"catalog"})


def client_for(gate: AccessGate) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url="https://catalog.wxyc.org")


UNCONFIGURED = object()


def gate(*, verifier: AccessVerifier | object | None = None) -> AccessGate:
    """A gate over a stub app: a working verifier by default, or none at all with ``UNCONFIGURED``."""
    if verifier is UNCONFIGURED:
        return AccessGate(inner_app, verifier=None, library_version="2026-12-01T01:35:50Z")
    chosen = verifier if isinstance(verifier, AccessVerifier) else AccessVerifier(CONFIG, jwks_client=StubJWKClient())
    return AccessGate(inner_app, verifier=chosen, library_version="2026-12-01T01:35:50Z")


async def test_valid_assertion_reaches_the_catalog() -> None:
    async with client_for(gate()) as client:
        response = await client.get("/library", headers={"Cf-Access-Jwt-Assertion": make_token()})
    assert response.status_code == 200
    assert response.text == "catalog"


async def test_service_token_assertion_reaches_the_catalog() -> None:
    token = make_token(email=None, common_name="refresh-job.access")
    async with client_for(gate()) as client:
        response = await client.get("/healthz.json", headers={"Cf-Access-Jwt-Assertion": token})
    assert response.status_code == 200


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(None, id="missing"),
        pytest.param("not-a-jwt", id="malformed"),
        pytest.param(make_token(exp=int(time.time()) - 60), id="expired"),
        pytest.param(make_token(aud=["some-other-app"]), id="wrong-aud"),
        pytest.param(make_token(iss="https://evil.cloudflareaccess.com"), id="wrong-iss"),
        pytest.param(make_token(key=OTHER_KEY), id="bad-signature"),
        pytest.param(make_token(email=None), id="no-identity"),
        pytest.param(make_token(exp=None), id="no-exp"),
    ],
)
async def test_request_without_a_valid_assertion_is_forbidden(token: str | None) -> None:
    headers = {"Cf-Access-Jwt-Assertion": token} if token else {}
    async with client_for(gate()) as client:
        response = await client.get("/library", headers=headers)
    assert response.status_code == 403
    assert "catalog" not in response.text


async def test_unset_config_forbids_everything_even_with_a_valid_token() -> None:
    async with client_for(gate(verifier=UNCONFIGURED)) as client:
        response = await client.get("/library", headers={"Cf-Access-Jwt-Assertion": make_token()})
    assert response.status_code == 403


async def test_healthz_needs_no_assertion_and_returns_no_catalog_data() -> None:
    async with client_for(gate(verifier=UNCONFIGURED)) as client:
        response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "library_version": "2026-12-01T01:35:50Z",
        "flowsheet_version": "unknown",
        "commit": "unknown",
    }


@pytest.mark.parametrize("path", ["/healthz/", "/healthz/../library", "/healthzx", "/library?x=/healthz"])
async def test_only_the_exact_healthz_path_is_exempt(path: str) -> None:
    async with client_for(gate()) as client:
        response = await client.get(path)
    assert response.status_code == 403


async def test_healthz_exemption_is_get_only() -> None:
    async with client_for(gate()) as client:
        response = await client.post("/healthz")
    assert response.status_code == 403


async def test_unreachable_certs_endpoint_is_a_503_and_an_error_log(caplog: pytest.LogCaptureFixture) -> None:
    failing = gate(verifier=AccessVerifier(CONFIG, jwks_client=StubJWKClient(fail=True)))
    with caplog.at_level(logging.INFO, logger="catalog_explorer.access"):
        async with client_for(failing) as client:
            response = await client.get("/library", headers={"Cf-Access-Jwt-Assertion": make_token()})
    assert response.status_code == 503
    assert any(r.levelno == logging.ERROR for r in caplog.records)


async def test_request_log_carries_a_hash_of_the_email_never_the_email(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="catalog_explorer.access"):
        async with client_for(gate()) as client:
            await client.get("/library.json?sql=select+1", headers={"Cf-Access-Jwt-Assertion": make_token()})
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert actor_hash(EMAIL, SALT) in logged
    assert EMAIL not in logged


def test_actor_hash_is_keyed_and_stable() -> None:
    assert actor_hash(EMAIL, SALT) == actor_hash(EMAIL, SALT)
    assert actor_hash(EMAIL, SALT) != actor_hash(EMAIL, b"other-salt")
    assert len(actor_hash(EMAIL, SALT)) == 16


S = SALT.decode()


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, None),
        ({"CF_ACCESS_TEAM_DOMAIN": TEAM, "CF_ACCESS_AUD": AUD}, None),
        ({"CF_ACCESS_TEAM_DOMAIN": TEAM, "QUERY_LOG_SALT": S}, None),
        ({"CF_ACCESS_AUD": AUD, "QUERY_LOG_SALT": S}, None),
        ({"CF_ACCESS_TEAM_DOMAIN": " ", "CF_ACCESS_AUD": AUD, "QUERY_LOG_SALT": S}, None),
        ({"CF_ACCESS_TEAM_DOMAIN": TEAM, "CF_ACCESS_AUD": AUD, "QUERY_LOG_SALT": " "}, None),
        ({"CF_ACCESS_TEAM_DOMAIN": TEAM, "CF_ACCESS_AUD": AUD, "QUERY_LOG_SALT": "x" * 31}, None),
        (
            {"CF_ACCESS_TEAM_DOMAIN": TEAM, "CF_ACCESS_AUD": AUD, "QUERY_LOG_SALT": S},
            AccessConfig(team_domain=TEAM, audience=AUD, log_salt=SALT),
        ),
        (
            {"CF_ACCESS_TEAM_DOMAIN": f"https://{TEAM}/", "CF_ACCESS_AUD": AUD, "QUERY_LOG_SALT": f" {S}\n"},
            AccessConfig(team_domain=TEAM, audience=AUD, log_salt=SALT),
        ),
    ],
    ids=["empty", "no-salt", "no-aud", "no-team", "blank-team", "blank-salt", "short-salt", "complete", "normalized"],
)
def test_config_needs_all_three_values_and_a_strong_salt(env: dict[str, str], expected: AccessConfig | None) -> None:
    assert AccessConfig.from_env(env) == expected


def test_a_slightly_early_token_is_accepted() -> None:
    # Cloudflare's clock may run a second or two ahead of the origin's.
    verifier = AccessVerifier(CONFIG, jwks_client=StubJWKClient())
    assert verifier.verify(make_token(iat=int(time.time()) + 5)) == EMAIL


def test_the_key_fetch_gives_up_well_inside_the_lambda_timeout() -> None:
    # Lambda's timeout is 10 s; PyJWT's default fetch timeout is 30 s, which would turn a hung certs endpoint into a
    # bare platform timeout instead of the gate's 503 and ERROR log.
    assert AccessVerifier(CONFIG)._jwks.timeout <= 3
