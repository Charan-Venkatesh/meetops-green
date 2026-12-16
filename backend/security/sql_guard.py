"""AST-based SQL validation for the read-only analytics tool.

Defense in depth (this is layer 1 of 4):
  1. this validator (sqlglot AST)      -> single SELECT, allowlisted views, safe functions, forced LIMIT
  2. restricted DB role `app_ro`       -> SELECT on two per-user views only
  3. per-user views via app.user_id    -> a user can only ever see their own meetings
  4. READ ONLY tx + statement_timeout  -> even a validator bug cannot write or hang the DB
The executed text is REGENERATED from the validated AST, never the raw input.
"""
from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from ..core.errors import GuardrailError

ALLOWED_TABLES = {"v_appointments", "v_members"}
MAX_SQL_LEN = 2000
# Unknown (non-standard) functions must be explicitly allowed; everything else is rejected.
ALLOWED_ANON_FUNCS = {"date_trunc", "to_char", "age", "now", "initcap", "split_part", "nullif", "greatest", "least"}
DENY_FUNCS = {
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_read_file", "pg_read_binary_file", "pg_ls_dir",
    "pg_stat_file", "lo_import", "lo_export", "dblink", "dblink_exec", "set_config", "current_setting",
    "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf", "copy", "query_to_xml",
    "database_to_xml", "pg_advisory_lock", "pg_notify", "txid_current", "version",
}
FORBIDDEN_NODES = (
    exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command, exp.Merge,
    exp.Into, exp.Lock, exp.Set, exp.Copy, exp.Grant, exp.TruncateTable, exp.Use, exp.Transaction,
    exp.Commit, exp.Rollback, exp.Pragma,
)


# Built-in "environment introspection" nodes sqlglot parses into dedicated classes (not Anonymous).
_INTROSPECTION = tuple(getattr(exp, n) for n in (
    "CurrentVersion", "CurrentDatabase", "CurrentUser", "SessionUser", "CurrentSchema", "CurrentSchemas",
    "CurrentCatalog", "CurrentRole", "User", "CurrentTimezone") if hasattr(exp, n))


def validate_readonly_sql(sql: str, max_rows: int = 100) -> str:
    """Return the safe, regenerated SQL text, or raise GuardrailError."""
    if not isinstance(sql, str) or not sql.strip():
        raise GuardrailError("empty query")
    if len(sql) > MAX_SQL_LEN:
        raise GuardrailError(f"query too long (max {MAX_SQL_LEN} chars)")
    if "\x00" in sql:
        raise GuardrailError("invalid character in query")
    if "--" in sql or "/*" in sql or "*/" in sql:
        raise GuardrailError("SQL comments are not allowed")

    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except SqlglotError as e:
        raise GuardrailError("query could not be parsed as valid SQL") from e
    if len(statements) != 1:
        raise GuardrailError("exactly one statement is allowed (no stacked queries)")

    tree = statements[0]
    if not isinstance(tree, exp.Select):
        raise GuardrailError(f"only SELECT statements are allowed (got {type(tree).__name__.upper()})")

    cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise GuardrailError(f"{type(node).__name__.upper()} is not allowed in a read-only query")
        if isinstance(node, exp.Table):
            if not isinstance(node.this, exp.Identifier):            # e.g. FROM pg_sleep(5), generate_series()
                raise GuardrailError("table-valued functions are not allowed")
            if node.args.get("db") or node.args.get("catalog"):
                raise GuardrailError("schema-qualified tables are not allowed")
            name = node.name.lower()
            if name not in ALLOWED_TABLES and name not in cte_names:
                raise GuardrailError(f"table '{node.name}' is not allowed; allowed: {sorted(ALLOWED_TABLES)}")
        if isinstance(node, exp.Anonymous):
            fname = node.name.lower()
            if fname in DENY_FUNCS or fname.startswith(("pg_", "lo_", "dblink")) or fname not in ALLOWED_ANON_FUNCS:
                raise GuardrailError(f"function '{node.name}' is not allowed")
        elif isinstance(node, _INTROSPECTION):
            raise GuardrailError(f"{type(node).__name__} introspection is not allowed")
        elif isinstance(node, exp.Func):
            if node.sql_name().lower() in DENY_FUNCS:
                raise GuardrailError(f"function '{node.sql_name()}' is not allowed")

    limit = tree.args.get("limit")
    try:
        current = int(limit.expression.name) if limit is not None else None
    except (ValueError, AttributeError):
        current = None
    if limit is None or current is None or current > max_rows:
        tree = tree.limit(max_rows)
    return tree.sql(dialect="postgres")
