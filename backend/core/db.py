"""Connection management: two small, bounded asyncpg pools with different DB roles."""
from __future__ import annotations

import json
import logging

import asyncpg

from .config import Settings, get_settings

log = logging.getLogger("meetops.db")


async def _init_conn(conn: asyncpg.Connection) -> None:
    """Per-connection setup: encode and decode json/jsonb as Python objects."""
    # jsonb <-> python objects
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class Database:
    """rw pool: service layer (no DDL). ro pool: guarded analytics only (SELECT on views)."""

    def __init__(self, settings: Settings | None = None):
        self.s = settings or get_settings()
        self.rw: asyncpg.Pool | None = None
        self.ro: asyncpg.Pool | None = None

    async def start(self) -> "Database":
        """Open the read-write and read-only connection pools (idempotent)."""
        if self.rw is None:
            self.rw = await asyncpg.create_pool(
                self.s.database_url_rw, min_size=1, max_size=self.s.rw_pool_max,
                command_timeout=30, max_inactive_connection_lifetime=300, init=_init_conn)
            self.ro = await asyncpg.create_pool(
                self.s.database_url_ro, min_size=0, max_size=self.s.ro_pool_max,
                command_timeout=10, max_inactive_connection_lifetime=60, init=_init_conn)
            log.info("db pools started rw_max=%s ro_max=%s", self.s.rw_pool_max, self.s.ro_pool_max)
        return self

    async def stop(self) -> None:
        """Close both connection pools."""
        for pool in (self.rw, self.ro):
            if pool is not None:
                await pool.close()
        self.rw = self.ro = None

    async def healthy(self) -> bool:
        """True when the database answers SELECT 1 within three seconds."""
        try:
            async with self.rw.acquire(timeout=3) as c:
                return await c.fetchval("SELECT 1") == 1
        except Exception:
            return False
