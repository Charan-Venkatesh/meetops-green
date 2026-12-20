"""Demo users + scoped tokens. DEMO ONLY: rotate or disable (SEED_DEMO=false) in real deployments."""
from __future__ import annotations

import asyncio
import hashlib

import asyncpg

from .core.config import get_settings

USERS = [
    ("Alice Johnson", "alice@example.com", "Asia/Kolkata", "demo-alice-token"),
    ("Rahul Sharma", "rahul@example.com", "Asia/Kolkata", "demo-rahul-token"),
    ("Priya Patel", "priya@example.com", "Asia/Kolkata", "demo-priya-token"),
    ("Sam Carter", "sam@example.com", "Europe/London", "demo-sam-token"),
]
SCOPES = ["appointments:read", "appointments:write", "reports:read", "agent:use"]


def hash_token(token: str) -> str:
    """SHA-256 hex digest of a bearer token; only hashes are ever stored."""
    return hashlib.sha256(token.encode()).hexdigest()


async def seed(admin_url: str | None = None) -> None:
    """Insert the demo organisation (four users with bearer tokens) when SEED_DEMO is enabled."""
    conn = await asyncpg.connect(admin_url or get_settings().database_url_admin)
    try:
        for name, email, tz, token in USERS:
            uid = await conn.fetchval(
                "INSERT INTO users(name,email,timezone) VALUES($1,$2,$3) "
                "ON CONFLICT (email) DO UPDATE SET name=EXCLUDED.name RETURNING id", name, email, tz)
            await conn.execute(
                "INSERT INTO api_tokens(token_hash,user_id,scopes,label) VALUES($1,$2,$3,'demo') "
                "ON CONFLICT (token_hash) DO NOTHING", hash_token(token), uid, SCOPES)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(seed())
