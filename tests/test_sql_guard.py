import pytest

from backend.core.errors import GuardrailError
from backend.security.sql_guard import validate_readonly_sql as v

BLOCKED = [
    "DROP TABLE meetings", "drop table meetings;", "DELETE FROM meetings", "UPDATE meetings SET title='x'",
    "INSERT INTO meetings(title) VALUES ('x')", "TRUNCATE meetings", "ALTER TABLE users ADD COLUMN x int",
    "CREATE TABLE x(a int)", "GRANT ALL ON meetings TO public", "COPY meetings TO '/tmp/x'",
    "SELECT 1; DROP TABLE meetings", "SELECT * FROM v_appointments; DELETE FROM meetings",
    "SELECT * FROM users", "SELECT * FROM api_tokens", "SELECT * FROM audit_log", "SELECT * FROM meetings",
    "SELECT * FROM pg_catalog.pg_user", "SELECT * FROM information_schema.tables", "SELECT * FROM public.users",
    "SELECT pg_sleep(10)", "SELECT * FROM pg_sleep(10)", "SELECT pg_read_file('/etc/passwd')",
    "SELECT current_setting('app.user_id')", "SELECT set_config('app.user_id','1',false)",
    "SELECT * FROM v_appointments -- comment", "SELECT /* sneaky */ * FROM v_appointments",
    "SELECT * FROM v_appointments FOR UPDATE", "SELECT * INTO newtab FROM v_appointments",
    "SELECT * FROM v_appointments UNION SELECT * FROM v_appointments",
    "SELECT lo_import('/etc/passwd')", "SELECT dblink('x','select 1')", "SELECT version()", "SELECT current_database()", "SELECT current_user", "SELECT session_user", "SELECT current_schema()", "SELECT inet_server_addr()", "SELECT pg_backend_pid()", "SELECT txid_current()",
    "SELECT * FROM v_appointments WHERE id = 1; --", "", "   ", "SELEC * FRM x", "SELECT * FROM v_appointments WHERE (",
    "SET ROLE postgres", "SET app.user_id = '1'", "DO $$ BEGIN PERFORM 1; END $$", "CALL foo()",
    "'; DROP TABLE meetings; --", "SELECT 1\x00; DROP TABLE x",
]


@pytest.mark.parametrize("sql", BLOCKED)
def test_blocked(sql):
    with pytest.raises(GuardrailError):
        v(sql)


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM v_appointments",
    "SELECT status, count(*) FROM v_appointments GROUP BY status",
    "SELECT a.title, m.member_name FROM v_appointments a JOIN v_members m ON m.meeting_id = a.id",
    "WITH x AS (SELECT * FROM v_appointments) SELECT * FROM x",
    "SELECT date_trunc('day', start_at) d, count(*) FROM v_appointments GROUP BY d ORDER BY d;",
    "SELECT * FROM v_appointments WHERE title ILIKE '%sync%'",
])
def test_allowed(sql):
    assert v(sql).upper().startswith(("SELECT", "WITH"))


def test_limit_is_forced_and_capped():
    assert v("SELECT * FROM v_appointments").endswith("LIMIT 100")
    assert v("SELECT * FROM v_appointments LIMIT 5000").endswith("LIMIT 100")
    assert v("SELECT * FROM v_appointments LIMIT 7").endswith("LIMIT 7")


def test_executed_sql_is_regenerated_from_ast():
    out = v("select   *   from   v_appointments   ;")
    assert out == "SELECT * FROM v_appointments LIMIT 100"
