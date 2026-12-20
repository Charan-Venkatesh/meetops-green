"""Tiny, explicit migration runner (ordered .sql files + schema_migrations table).

Run:  python -m backend.migrate
Idempotent: already-applied files are skipped. Runs with the ADMIN url (owner role).
"""
from __future__ import annotations

import asyncio
import os
import pathlib

import asyncpg

from .core.config import get_settings

MIGRATIONS = pathlib.Path(__file__).resolve().parent.parent / "migrations"


async def migrate(admin_url: str | None = None) -> list[str]:
    """Apply every SQL file in migrations/ once, in order, using the admin connection; returns the names applied."""
    url = admin_url or get_settings().database_url_admin
    rw_pw = os.getenv("APP_RW_PASSWORD", "app_rw_pw")
    ro_pw = os.getenv("APP_RO_PASSWORD", "app_ro_pw")
    conn = await asyncpg.connect(url)
    applied: list[str] = []
    try:
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
        await conn.execute("SELECT pg_advisory_lock(727274)")   # safe if several containers race
        done = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in done:
                continue
            sql = f.read_text().replace("%%RW_PW%%", rw_pw).replace("%%RO_PW%%", ro_pw)
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute("INSERT INTO schema_migrations(name) VALUES ($1)", f.name)
            applied.append(f.name)
        await conn.execute("SELECT pg_advisory_unlock(727274)")
    finally:
        await conn.close()
    return applied


if __name__ == "__main__":
    out = asyncio.run(migrate())
    print("applied:", out or "nothing (up to date)")
    if os.getenv("SEED_DEMO", "true").lower() == "true":
        from .seed import seed
        asyncio.run(seed())
