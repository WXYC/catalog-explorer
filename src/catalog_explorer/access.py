"""Cloudflare Access origin check for the catalog explorer.

Cloudflare Access only protects traffic that comes through Cloudflare. The origin can be reached without it (a host's
own endpoint, or a direct connection to the origin under the public hostname), so this ASGI wrapper refuses every
request that does not carry a valid ``Cf-Access-Jwt-Assertion``: an RS256 token signed by the team's Access
keys, for this application's AUD tag, from the team's issuer, and not expired.

The check fails closed. With any of ``CF_ACCESS_TEAM_DOMAIN``, ``CF_ACCESS_AUD`` or ``QUERY_LOG_SALT`` unset, every
request is refused. The one exemption is ``GET /healthz`` (exact path), which returns the served ``library.db`` version
and no catalog data, for the deploy job's post-deploy check.

Request logs carry a keyed hash of the verified identity, never the email, so the logs do not become a store of
DJs' personal data.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError

log = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Any]]
Send = Callable[[Any], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

ASSERTION_HEADER = b"cf-access-jwt-assertion"
HEALTHZ_PATH = "/healthz"
_MAX_LOGGED_TARGET = 500
MIN_SALT_LENGTH = 32
"""A shorter log salt is refused: against a short key, hashing each address on the small, known DJ allowlist would
re-identify who ran which query."""
JWKS_TIMEOUT_SECONDS = 3
"""Well inside the Lambda timeout (10 s), so a hung certs endpoint still ends in the gate's 503 and ERROR log."""
CLOCK_LEEWAY_SECONDS = 10
"""Tolerates Cloudflare's clock running slightly ahead of the origin's, which would otherwise reject a fresh token."""


@dataclass(frozen=True)
class AccessConfig:
    """Where to verify Access assertions, and the key for hashing identities in logs."""

    team_domain: str
    """The Zero Trust team domain, e.g. ``wxyc.cloudflareaccess.com``."""
    audience: str
    """The Access application's AUD tag."""
    log_salt: bytes
    """HMAC key for :func:`actor_hash`."""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> AccessConfig | None:
        """Read the config from ``env``; ``None`` (refuse everything) unless all three values are set and the salt is
        at least :data:`MIN_SALT_LENGTH` characters."""
        team = env.get("CF_ACCESS_TEAM_DOMAIN", "").strip().removeprefix("https://").rstrip("/")
        audience = env.get("CF_ACCESS_AUD", "").strip()
        salt = env.get("QUERY_LOG_SALT", "").strip()
        if not (team and audience and len(salt) >= MIN_SALT_LENGTH):
            return None
        return cls(team_domain=team, audience=audience, log_salt=salt.encode())


def actor_hash(identity: str, salt: bytes) -> str:
    """A stable, keyed, non-reversible handle for ``identity`` that is safe to write to logs."""
    return hmac.new(salt, identity.strip().lower().encode(), hashlib.sha256).hexdigest()[:16]


class AccessVerifier:
    """Verifies ``Cf-Access-Jwt-Assertion`` tokens against the team's published signing keys."""

    def __init__(self, config: AccessConfig, *, jwks_client: PyJWKClient | None = None) -> None:
        self.config = config
        self._issuer = f"https://{config.team_domain}"
        self._jwks = jwks_client or PyJWKClient(
            f"{self._issuer}/cdn-cgi/access/certs", cache_keys=True, timeout=JWKS_TIMEOUT_SECONDS
        )

    def verify(self, token: str) -> str:
        """Return the token's identity (the user's email, or a service token's common name).

        Raises :class:`jwt.InvalidTokenError` for a token that is not valid for this application, and
        :class:`jwt.exceptions.PyJWKClientConnectionError` when the signing keys cannot be fetched.
        """
        signing_key = self._jwks.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self.config.audience,
            issuer=self._issuer,
            leeway=CLOCK_LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
        identity = claims.get("email") or claims.get("common_name")
        if not isinstance(identity, str) or not identity:
            raise jwt.InvalidTokenError("assertion carries no email or common_name")
        return identity


class AccessGate:
    """ASGI wrapper that admits only requests with a valid Access assertion."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        verifier: AccessVerifier | None,
        library_version: str,
        flowsheet_version: str = "unknown",
        commit: str = "unknown",
    ) -> None:
        """``verifier`` is ``None`` when the Access config is incomplete; every request but healthz is then refused."""
        self._app = app
        self._verifier = verifier
        self._healthz_body = json.dumps(
            {
                "ok": True,
                "library_version": library_version,
                "flowsheet_version": flowsheet_version,
                "commit": commit,
            }
        ).encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            return  # Datasette serves no websockets; dropping the connection unanswered refuses it.

        if scope["path"] == HEALTHZ_PATH and scope["method"] == "GET":
            await _respond(send, 200, self._healthz_body, b"application/json")
            return

        token = _header(scope, ASSERTION_HEADER)
        if self._verifier is None or token is None:
            await _respond(send, 403, b"Forbidden", b"text/plain")
            return
        try:
            identity = await asyncio.to_thread(self._verifier.verify, token)
        except PyJWKClientConnectionError as exc:
            log.error("cannot fetch Cloudflare Access signing keys: %s", exc)
            await _respond(send, 503, b"Access verification unavailable", b"text/plain")
            return
        except (jwt.InvalidTokenError, PyJWKClientError) as exc:
            log.info("refused request with invalid Access assertion: %s", type(exc).__name__)
            await _respond(send, 403, b"Forbidden", b"text/plain")
            return

        target = scope["path"]
        if scope.get("query_string"):
            target += "?" + scope["query_string"].decode("latin-1")
        log.info(
            "request actor=%s %s %s",
            actor_hash(identity, self._verifier.config.log_salt),
            scope["method"],
            target[:_MAX_LOGGED_TARGET],
        )
        await self._app(scope, receive, send)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return bytes(value).decode("latin-1")
    return None


async def _respond(send: Send, status: int, body: bytes, content_type: bytes) -> None:
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", content_type)]})
    await send({"type": "http.response.body", "body": body})
