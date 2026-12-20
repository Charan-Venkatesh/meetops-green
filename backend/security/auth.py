"""Scoped bearer-token authentication. The AI is never the authority: every interface
(REST, MCP, agent) resolves a Principal from a token and the service layer enforces scopes."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from ..core.errors import AuthError, PermissionDeniedError


@dataclass(frozen=True)
class Principal:
    """The authenticated caller: identity, time zone and granted scopes."""
    user_id: int
    name: str
    email: str
    timezone: str
    scopes: frozenset[str]

    def require(self, scope: str) -> None:
        """Raise PermissionDeniedError unless the caller holds the given scope."""
        if scope not in self.scopes:
            raise PermissionDeniedError(f"missing required scope '{scope}'")


def hash_token(token: str) -> str:
    """SHA-256 hex digest of a bearer token, as stored in api_tokens."""
    return hashlib.sha256(token.encode()).hexdigest()


def extract_bearer(header: str | None) -> str:
    """Return the token from an 'Authorization: Bearer ...' header or raise AuthError."""
    if not header or not header.lower().startswith("bearer "):
        raise AuthError("missing bearer token")
    token = header[7:].strip()
    if not token:
        raise AuthError("empty bearer token")
    return token


async def authenticate(db, token: str) -> Principal:
    """Resolve a bearer token to a Principal by looking up its hash; raises AuthError if unknown."""
    row = await db.rw.fetchrow(
        "SELECT u.id, u.name, u.email, u.timezone, t.scopes FROM api_tokens t "
        "JOIN users u ON u.id = t.user_id WHERE t.token_hash = $1", hash_token(token))
    if row is None:
        raise AuthError("invalid token")
    return Principal(row["id"], row["name"], row["email"], row["timezone"], frozenset(row["scopes"]))
