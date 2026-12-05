"""Test doubles for Cloudflare Access: a signing key pair and tokens shaped like Access's."""

import time
from dataclasses import dataclass
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

TEAM_DOMAIN = "testteam.cloudflareaccess.com"
AUD = "test-aud-tag"
ISSUER = f"https://{TEAM_DOMAIN}"


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = new_key()


@dataclass
class _Key:
    key: Any


class FakeKeySource:
    """Stands in for PyJWKClient: knows the public half of SIGNING_KEY under kid 'k1'."""

    def __init__(self, private_key: rsa.RSAPrivateKey = SIGNING_KEY) -> None:
        self._public = private_key.public_key()

    def get_signing_key_from_jwt(self, token: str) -> _Key:
        kid = jwt.get_unverified_header(token).get("kid")
        if kid != "k1":
            raise jwt.PyJWKClientError(f'Unable to find a signing key that matches: "{kid}"')
        return _Key(self._public)


def make_token(
    email: str | None,
    *,
    aud: str = AUD,
    iss: str = ISSUER,
    expires_in: int = 3600,
    key: rsa.RSAPrivateKey = SIGNING_KEY,
    kid: str = "k1",
    extra: dict[str, Any] | None = None,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {"aud": [aud], "iss": iss, "iat": now, "nbf": now, "exp": now + expires_in,
                              "sub": "user-id", "type": "app", **(extra or {})}
    if email is not None:
        claims["email"] = email
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})
