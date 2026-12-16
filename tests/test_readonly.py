import asyncpg
import pytest

from backend.core.errors import GuardrailError, PermissionDeniedError
from backend.services.appointments import AppointmentService
from backend.services.reports import ReportService
from tests.conftest import at


async def seed_meetings(db, alice, sam):
    svc = AppointmentService(db)
    await svc.book(alice, "Alice-Rahul", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await svc.book(alice, "Alice-solo", at(1, 12), at(1, 12, 30), [])
    await svc.book(sam, "Sam-private", at(1, 13), at(1, 13, 30), ["priya@example.com"])


async def test_query_returns_only_the_callers_meetings(db, alice, sam, rahul):
    await seed_meetings(db, alice, sam)
    rep = ReportService(db)
    a = await rep.query_readonly(alice, "SELECT title FROM v_appointments ORDER BY title")
    assert [r["title"] for r in a["rows"]] == ["Alice-Rahul", "Alice-solo"]          # never 'Sam-private'
    s = await rep.query_readonly(sam, "SELECT count(*) AS n FROM v_appointments")
    assert s["rows"][0]["n"] == 1
    r = await rep.query_readonly(rahul, "SELECT title FROM v_appointments")
    assert [x["title"] for x in r["rows"]] == ["Alice-Rahul"]


async def test_aggregation_works(db, alice, sam):
    await seed_meetings(db, alice, sam)
    out = await ReportService(db).query_readonly(
        alice, "SELECT m.member_name, count(*) AS meetings FROM v_members m GROUP BY m.member_name ORDER BY 2 DESC, 1")
    assert out["row_count"] == 2 and out["rows"][0]["member_name"] == "Alice Johnson"


async def test_blocked_queries_are_logged_in_audit(db, alice):
    rep = ReportService(db)
    for sql in ["DROP TABLE meetings", "SELECT * FROM users", "SELECT 1; DELETE FROM meetings", "SELECT pg_sleep(9)"]:
        with pytest.raises(GuardrailError):
            await rep.query_readonly(alice, sql)
    rows = await db.rw.fetch("SELECT decision FROM audit_log WHERE action='sql.query'")
    assert [r["decision"] for r in rows] == ["blocked"] * 4
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 0


async def test_requires_reports_scope(db, alice):
    from dataclasses import replace
    with pytest.raises(PermissionDeniedError):
        await ReportService(db).query_readonly(replace(alice, scopes=frozenset({"appointments:read"})), "SELECT 1")


async def test_row_cap(db, alice):
    svc = AppointmentService(db)
    for i in range(3):
        await svc.book(alice, f"m{i}", at(1 + i, 10), at(1 + i, 10, 30), [])
    out = await ReportService(db).query_readonly(alice, "SELECT * FROM v_appointments LIMIT 100000")
    assert "LIMIT 100" in out["sql_executed"] and out["row_count"] == 3


# ---- layer 2-4: even if the validator were bypassed, the database itself refuses ----
async def test_ro_role_cannot_write_or_read_base_tables(db):
    async with db.ro.acquire() as c:
        for stmt in ["INSERT INTO users(name,email) VALUES ('x','x@x')", "DELETE FROM meetings", "DROP TABLE meetings",
                     "SELECT * FROM users", "SELECT * FROM api_tokens", "SELECT * FROM meetings", "CREATE TABLE t(a int)"]:
            with pytest.raises((asyncpg.InsufficientPrivilegeError, asyncpg.ReadOnlySQLTransactionError)):
                await c.execute(stmt)


async def test_ro_pool_is_bounded_and_statement_timeout_is_enforced(db):
    assert db.ro.get_max_size() == 3
    async with db.ro.acquire() as c, c.transaction(readonly=True):
        await c.execute("SELECT set_config('statement_timeout','300',true)")
        with pytest.raises(asyncpg.QueryCanceledError):
            await c.execute("SELECT pg_sleep(5)")


async def test_view_shows_nothing_without_user_context(db):
    async with db.ro.acquire() as c:
        assert await c.fetchval("SELECT count(*) FROM v_appointments") == 0
