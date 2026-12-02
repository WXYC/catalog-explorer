"""Shared Cloudflare Access test doubles: a fixed signing key, a stub JWKS client and a token factory."""

import json
import time
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKClient
from jwt.algorithms import RSAAlgorithm
from jwt.exceptions import PyJWKClientConnectionError

TEAM = "wxyc.cloudflareaccess.com"
AUD = "aud-tag-123"
SALT = b"test-salt-for-actor-hashes-0123456789"  # at least MIN_SALT_LENGTH
EMAIL = "dj@example.org"

SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "key-1"


class StubJWKClient(PyJWKClient):
    """A JWKS client that serves a fixed key set instead of fetching the team's certs URL."""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__(f"https://{TEAM}/cdn-cgi/access/certs")
        self._fail = fail

    def fetch_data(self) -> Any:
        if self._fail:
            raise PyJWKClientConnectionError("certs endpoint unreachable")
        jwk = json.loads(RSAAlgorithm.to_jwk(SIGNING_KEY.public_key()))
        jwk.update({"kid": KID, "alg": "RS256", "use": "sig"})
        return {"keys": [jwk]}


def make_token(*, key: Any = SIGNING_KEY, **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "aud": [AUD],
        "iss": f"https://{TEAM}",
        "email": EMAIL,
        "iat": now,
        "exp": now + 600,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})
