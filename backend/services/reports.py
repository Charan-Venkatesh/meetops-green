"""Guarded read-only SQL execution (analytics tool)."""
from __future__ import annotations

from ..core.config import Settings, get_settings
from ..core.db import Database
from ..core.errors import GuardrailError
from ..security.auth import Principal
from ..security.sql_guard import validate_readonly_sql
from .common import jsonable


class ReportService:
    """Read-only analytics: runs guarded SELECT statements on the read-only connection."""
    def __init__(self, db: Database, settings: Settings | None = None):
        self.db, self.s = db, settings or get_settings()

    async def _audit(self, uid, decision, detail):
        """Best-effort audit row for a SQL attempt (allowed, blocked or error)."""
        try:
            await self.db.rw.execute(
                "INSERT INTO audit_log(actor_user_id, action, decision, detail) VALUES($1,'sql.query',$2,$3)",
                uid, decision, jsonable(detail))
        except Exception:
            pass

    async def query_readonly(self, actor: Principal, sql: str) -> dict:
        """Validate the SQL with the AST guard, run it as app_ro in a read-only transaction, and audit the outcome."""
        actor.require("reports:read")
        try:
            safe_sql = validate_readonly_sql(sql, self.s.ro_max_rows)
        except GuardrailError as e:
            await self._audit(actor.user_id, "blocked", {"sql": str(sql)[:500], "reason": e.message})
            raise
        async with self.db.ro.acquire(timeout=5) as c:
            async with c.transaction(readonly=True):
                # transaction-local settings: row visibility + hard timeout
                await c.execute("SELECT set_config('app.user_id', $1, true), "
                                "set_config('statement_timeout', $2, true)",
                                str(actor.user_id), str(self.s.ro_statement_timeout_ms))
                try:
                    rows = await c.fetch(safe_sql)
                except Exception as e:                      # timeouts, permission errors, bad columns...
                    await self._audit(actor.user_id, "error", {"sql": safe_sql, "error": type(e).__name__})
                    raise GuardrailError(f"query failed: {type(e).__name__}: {str(e)[:200]}") from e
        data = [jsonable(dict(r)) for r in rows]
        await self._audit(actor.user_id, "allowed", {"sql": safe_sql, "rows": len(data)})
        return {"sql_executed": safe_sql, "row_count": len(data), "rows": data}
