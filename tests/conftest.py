import asyncio
import datetime as dt
import os
import socket
import subprocess
import sys
import time

import asyncpg
import pytest
import pytest_asyncio

ADMIN_BASE = os.getenv("TEST_ADMIN_URL", "postgresql://postgres:postgres@localhost:5432")
TEST_DB = "meetops_test"
MCP_PORT = 8021

os.environ.update(
    DATABASE_URL_ADMIN=f"{ADMIN_BASE}/{TEST_DB}",
    DATABASE_URL_RW=f"postgresql://app_rw:app_rw_pw@localhost:5432/{TEST_DB}",
    DATABASE_URL_RO=f"postgresql://app_ro:app_ro_pw@localhost:5432/{TEST_DB}",
    MCP_URL=f"http://localhost:{MCP_PORT}/mcp",
    RUN_OUTBOX_WORKER="false",
)

from backend.core.db import Database  # noqa: E402
from backend.migrate import migrate  # noqa: E402
from backend.security.auth import authenticate  # noqa: E402
from backend.seed import seed  # noqa: E402


@pytest_asyncio.fixture(scope="session", autouse=True)
async def _database():
    conn = await asyncpg.connect(f"{ADMIN_BASE}/postgres")
    await conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
    await conn.execute(f"CREATE DATABASE {TEST_DB}")
    await conn.close()
    await migrate()
    await seed()
    yield


@pytest_asyncio.fixture(scope="session")
async def db(_database):
    d = await Database().start()
    yield d
    await d.stop()


@pytest_asyncio.fixture(autouse=True)
async def _clean(db):
    conn = await asyncpg.connect(os.environ["DATABASE_URL_ADMIN"])
    await conn.execute("TRUNCATE meetings, conversations, audit_log, idempotency_keys, notification_outbox RESTART IDENTITY CASCADE")
    await conn.execute("DELETE FROM contact_groups")
    await conn.execute("DELETE FROM users WHERE created_by IS NOT NULL OR self_registered")      # contacts / Google users added by tests
    await conn.close()
    yield


@pytest_asyncio.fixture(scope="session")
async def alice(db):
    return await authenticate(db, "demo-alice-token")


@pytest_asyncio.fixture(scope="session")
async def rahul(db):
    return await authenticate(db, "demo-rahul-token")


@pytest_asyncio.fixture(scope="session")
async def priya(db):
    return await authenticate(db, "demo-priya-token")


@pytest_asyncio.fixture(scope="session")
async def sam(db):
    return await authenticate(db, "demo-sam-token")


@pytest.fixture(scope="session")
def mcp_server(_database):
    env = {**os.environ, "PORT": str(MCP_PORT)}
    proc = subprocess.Popen([sys.executable, "-m", "backend.mcp_server.main"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            socket.create_connection(("localhost", MCP_PORT), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError("MCP server did not start")
    yield f"http://localhost:{MCP_PORT}/mcp"
    proc.terminate()
    proc.wait(timeout=10)


def at(days: int = 1, hour: int = 10, minute: int = 0, tz=dt.timezone.utc) -> dt.datetime:
    """A future, weekday-agnostic timestamp: `days` from now at hour:minute (UTC by default)."""
    d = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)
    return d.replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(tz)
