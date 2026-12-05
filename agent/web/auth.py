"""Sign-in: trust the identity Cloudflare Access puts in Cf-Access-Jwt-Assertion, after verifying it.

Cloudflare Access signs a JWT for every request it lets through. We check its
signature against the team's public keys, its audience (the Access application's
AUD tag), issuer, and expiry, then take the email claim and check it against the
allowlist. Nothing else in the request is trusted for identity.
"""

import logging
from dataclasses import dataclass
from typing import Any, Protocol

import jwt
from fastapi import Request

from agent.web.settings import WebSettings

log = logging.getLogger(__name__)

JWT_HEADER = "cf-access-jwt-assertion"
# Headers Cloudflare adds to requests it proxies. Dev mode refuses any request that has one,
# so a dev server reached through the tunnel by mistake serves nobody.
CLOUDFLARE_HEADERS = (
    "cf-ray",
    "cf-connecting-ip",
    "cf-access-jwt-assertion",
    "cf-access-authenticated-user-email",
    "cf-visitor",
    "cf-ipcountry",
    "cdn-loop",
)
CLOCK_SKEW_S = 30


class AuthError(Exception):
    def __init__(self, status: int, message: str, email: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.email = email


@dataclass(frozen=True)
class User:
    email: str


class SigningKeySource(Protocol):
    def get_signing_key_from_jwt(self, token: str) -> Any: ...


class CloudflareAccessVerifier:
    def __init__(self, team_domain: str, aud: str, keys: SigningKeySource | None = None) -> None:
        team_domain = team_domain.removeprefix("https://").rstrip("/")
        self.issuer = f"https://{team_domain}"
        self.aud = aud
        # PyJWKClient caches the keys and refetches when a token names an unknown key (rotation).
        self._keys = keys or jwt.PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", lifespan=3600, timeout=10)

    def verify(self, token: str) -> str:
        """Return the verified, lowercased email, or raise AuthError."""
        try:
            key = self._keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.aud,
                issuer=self.issuer,
                leeway=CLOCK_SKEW_S,
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except jwt.PyJWKClientConnectionError as exc:
            log.error("could not fetch Cloudflare Access keys: %s", exc)
            raise AuthError(503, "Couldn't reach Cloudflare to check your sign-in. Try again in a minute.") from exc
        except (jwt.PyJWTError, ValueError) as exc:
            # Never log the token itself.
            log.warning("rejected Cloudflare Access token: %s", type(exc).__name__)
            raise AuthError(403, "Your sign-in could not be verified. Sign in again.") from exc
        email = claims.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise AuthError(403, "This sign-in has no email address (service tokens can't use the app).")
        return email.strip().lower()


class Authenticator:
    def __init__(self, settings: WebSettings, verifier: CloudflareAccessVerifier | None = None) -> None:
        self.settings = settings
        self._verifier = verifier

    def __call__(self, request: Request) -> User:
        s = self.settings
        if s.dev_mode:
            if any(h in request.headers for h in CLOUDFLARE_HEADERS):
                raise AuthError(403, "This server runs in local dev mode and refuses requests that come through Cloudflare.")
            return User(s.dev_user)  # type: ignore[arg-type]
        missing = s.missing()
        if missing:
            raise AuthError(503, f"Sign-in is not configured on the server yet (missing {', '.join(missing)}).")
        token = request.headers.get(JWT_HEADER)
        if not token:
            raise AuthError(401, "You're not signed in. Open the app through its public address to sign in.")
        email = self._get_verifier().verify(token)
        if email not in s.allowed_emails:
            log.info("signed-in email not on the allowlist")
            raise AuthError(403, f"You're signed in as {email}, but that email isn't on the invite list.", email=email)
        return User(email)

    def _get_verifier(self) -> CloudflareAccessVerifier:
        if self._verifier is None:
            self._verifier = CloudflareAccessVerifier(self.settings.team_domain, self.settings.aud)  # type: ignore[arg-type]
        return self._verifier
