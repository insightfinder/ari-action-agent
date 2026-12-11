"""Signed request tokens: `Authorization: Bearer <JWT>`, one per request.

What an API key cannot do: a token names its caller (`sub`), is good for this agent only
(`aud`), expires within minutes (`exp`, with the lifetime itself capped) and is accepted once
(`jti`). So a token read from a log or a proxy is worth nothing a few minutes later, and nothing
at all once it has been used. The signer holds a private key this agent never sees; the agent
holds public keys only, several at a time so one can be rotated in before the old one is retired.

The caller contract is in docs/DEVELOPER_GUIDE.md §11.
"""

import time
from dataclasses import dataclass

from common.a2a_server.jws import (
    SUPPORTED_ALGORITHMS,
    KeyConfigError,
    KeySet,
    ReplayCache,
    TokenError,
    check_lifetime,
    string_claim,
    verify_compact,
)
from common.settings import DEFAULT_PUBLIC_URL, Settings


@dataclass(frozen=True)
class RequestToken:
    subject: str
    issuer: str
    token_id: str


def audience_matches(claims: dict, audience: str) -> bool:
    """`aud` is one string or a list of them (RFC 7519 §4.1.3)."""
    value = claims.get("aud")
    if isinstance(value, str):
        return value == audience
    if isinstance(value, list):
        return any(isinstance(item, str) and item == audience for item in value)
    return False


class RequestTokenVerifier:
    def __init__(self, settings: Settings):
        self.keys = KeySet("AGENT_JWT_PUBLIC_KEYS", settings.agent_jwt_public_keys, settings.agent_jwt_public_keys_file)
        self.algorithms = frozenset(settings.jwt_algorithm_set)
        self.issuers = frozenset(settings.jwt_issuer_set)
        self.audience = settings.jwt_audience
        self.max_lifetime = settings.agent_jwt_max_lifetime_seconds
        self.skew = settings.agent_token_clock_skew_seconds
        self._replays = ReplayCache()
        # Refuse to start half-configured: a JWT mode that can verify nothing would either lock
        # every caller out or, worse, tempt someone to fall back to keys.
        if not self.algorithms or not self.algorithms <= SUPPORTED_ALGORITHMS:
            raise KeyConfigError(f"AGENT_JWT_ALGORITHMS must name one or more of {sorted(SUPPORTED_ALGORITHMS)}")
        if not self.keys.keys():
            raise KeyConfigError("AGENT_AUTH_MODE accepts JWTs but no public key is configured (AGENT_JWT_PUBLIC_KEYS[_FILE])")
        if not self.issuers:
            raise KeyConfigError("AGENT_AUTH_MODE accepts JWTs but AGENT_JWT_ISSUERS is empty")
        if not self.audience:
            raise KeyConfigError("AGENT_AUTH_MODE accepts JWTs but there is no audience (AGENT_JWT_AUDIENCE or AGENT_PUBLIC_URL)")
        # `aud` is what stops a token minted for one agent from working on another, and the
        # built-in public URL is the same on every agent that has not set one.
        if self.audience == DEFAULT_PUBLIC_URL:
            raise KeyConfigError(
                f"AGENT_AUTH_MODE accepts JWTs but the audience is the built-in default ({DEFAULT_PUBLIC_URL}): "
                "set AGENT_JWT_AUDIENCE or AGENT_PUBLIC_URL to this agent's own URL"
            )
        if not (0 < self.max_lifetime <= 3600) or not (0 <= self.skew <= 300):
            raise KeyConfigError("AGENT_JWT_MAX_LIFETIME_SECONDS must be in (0, 3600] and AGENT_TOKEN_CLOCK_SKEW_SECONDS in [0, 300]")

    def verify(self, token: str, now: float | None = None) -> RequestToken:
        """Raises TokenError. The replay check is last, so a token that fails any other test
        does not use up its id."""
        now = time.time() if now is None else now
        claims, _ = verify_compact(token, self.keys.keys(), self.algorithms)
        issuer = string_claim(claims, "iss")
        if issuer not in self.issuers:
            raise TokenError("wrong_issuer")
        if not audience_matches(claims, self.audience):
            raise TokenError("wrong_audience")
        subject = string_claim(claims, "sub")
        token_id = string_claim(claims, "jti")
        _, expires_at = check_lifetime(claims, now, self.max_lifetime, self.skew)
        self._replays.use(f"{issuer}\x00{token_id}", expires_at + self.skew, now)
        return RequestToken(subject=subject, issuer=issuer, token_id=token_id)
