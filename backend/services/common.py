from __future__ import annotations

import datetime as dt
import functools
import inspect
import json
from typing import Any
from zoneinfo import ZoneInfo

from ..core.errors import DomainError, ValidationError

REDACT_KEYS = {"token", "password", "secret", "api_key", "authorization", "idempotency_key"}


def to_utc(value: dt.datetime | str, tz_name: str) -> dt.datetime:
    """Aware datetimes are converted to UTC; NAIVE ones are interpreted in the caller's timezone."""
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as e:
            raise ValidationError(f"invalid datetime '{value}', use ISO-8601 e.g. 2026-12-16T10:00:00") from e
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo(tz_name))
    return value.astimezone(dt.timezone.utc)


def local_iso(value: dt.datetime, tz_name: str) -> str:
    """Format an instant in the given IANA time zone, to the minute."""
    return value.astimezone(ZoneInfo(tz_name)).isoformat(timespec="minutes")


def jsonable(obj: Any) -> Any:
    """Make DB values JSON-safe (datetimes, Decimals, UUIDs, ranges...)."""
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [jsonable(v) for v in obj]
    return str(obj)


def redact(data: Any) -> Any:
    """Copy of the data with secret-looking keys replaced by '***' (used before logging or auditing)."""
    if isinstance(data, dict):
        return {k: ("***" if k.lower() in REDACT_KEYS else redact(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [redact(v) for v in data]
    return data


def audited(action: str):
    """Writes an audit_log row for every call: allowed (with result id) or denied/error."""
    def deco(fn):
        """Wrap a service method so each call is written to audit_log."""
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrapper(self, actor, *args, **kwargs):
            """Run the method, then record allowed, denied, blocked or error in audit_log with redacted arguments."""
            bound = sig.bind(self, actor, *args, **kwargs)
            bound.apply_defaults()
            detail = redact({k: jsonable(v) for k, v in bound.arguments.items() if k not in ("self", "actor")})
            try:
                result = await fn(self, actor, *args, **kwargs)
            except DomainError as e:
                decision = "denied" if e.code in ("permission_denied", "unauthenticated") else \
                    "blocked" if e.code == "guardrail_blocked" else "error"
                await self.audit(actor.user_id, action, decision, {**detail, "error": e.code, "message": e.message})
                raise
            rid = result.get("id") if isinstance(result, dict) else None
            await self.audit(actor.user_id, action, "allowed", {**detail, **({"meeting_id": rid} if rid else {})})
            return result
        return wrapper
    return deco
