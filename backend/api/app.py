"""REST adapter. Contains NO business logic: validates input, resolves the Principal, calls services."""

import datetime as dt
import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..core.config import get_settings
from ..core.db import Database
from ..core.errors import AuthError, DomainError
from ..security.auth import Principal, authenticate, extract_bearer
from ..services.appointments import AppointmentService
from ..services.notifications import OutboxWorker
from ..services.reports import ReportService

log = logging.getLogger("meetops.api")


class BookIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    start_at: dt.datetime
    end_at: dt.datetime
    member_emails: list[str] = []
    group: str | None = Field(default=None, max_length=80)


class SeparateIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    start_at: dt.datetime
    end_at: dt.datetime
    emails: list[str] = []
    group: str | None = Field(default=None, max_length=80)


class ImportIn(BaseModel):
    contacts: list[ContactIn] = Field(min_length=1, max_length=200)


class GroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    emails: list[str] = Field(default=[], max_length=50)


class RescheduleIn(BaseModel):
    start_at: dt.datetime
    end_at: dt.datetime
    expected_version: int | None = None


class CancelIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class ContactIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=254)
    timezone: str | None = None


class MembersIn(BaseModel):
    emails: list[str] = Field(min_length=1, max_length=50)


class QueryIn(BaseModel):
    sql: str = Field(min_length=1, max_length=2000)


def build_router(db: Database):
    from fastapi import APIRouter
    appts, reports = AppointmentService(db), ReportService(db)
    r = APIRouter()

    async def principal(authorization: Annotated[str | None, Header()] = None) -> Principal:
        return await authenticate(db, extract_bearer(authorization))
    P = Annotated[Principal, Depends(principal)]

    @r.post("/appointments", status_code=201)
    async def book(body: BookIn, who: P, idempotency_key: Annotated[str | None, Header()] = None):
        return await appts.book(who, body.title, body.start_at, body.end_at, body.member_emails, idempotency_key, body.group)

    @r.post("/appointments/separate", status_code=201)
    async def book_separately(body: SeparateIn, who: P):
        return await appts.book_separately(who, body.title, body.start_at, body.end_at, body.emails, body.group)

    @r.get("/appointments")
    async def list_(who: P, start: dt.datetime | None = None, end: dt.datetime | None = None,
                    status: str | None = None, limit: int = Query(50, ge=1, le=200)):
        return await appts.list(who, start, end, status, limit)

    @r.get("/appointments/{mid}")
    async def get(mid: int, who: P):
        return await appts.get(who, mid)

    @r.patch("/appointments/{mid}")
    async def reschedule(mid: int, body: RescheduleIn, who: P):
        return await appts.reschedule(who, mid, body.start_at, body.end_at, body.expected_version)

    @r.post("/appointments/{mid}/cancel")
    async def cancel(mid: int, who: P, body: CancelIn | None = None):
        return await appts.cancel(who, mid, body.reason if body else None)

    @r.post("/appointments/{mid}/members")
    async def add_members(mid: int, body: MembersIn, who: P):
        return await appts.add_members(who, mid, body.emails)

    @r.delete("/appointments/{mid}/members/{email}")
    async def remove_member(mid: int, email: str, who: P):
        return await appts.remove_members(who, mid, [email])

    @r.get("/members")
    async def find_members(q: Annotated[str, Query(min_length=1, max_length=100)], who: P):
        return await appts.find_members(who, q)

    @r.post("/contacts", status_code=201)
    async def add_contact(body: ContactIn, who: P):
        return await appts.add_contact(who, body.name, body.email, body.timezone)

    @r.get("/contacts")
    async def list_contacts(who: P):
        return await appts.list_contacts(who)

    @r.post("/contacts/import", status_code=201)
    async def import_contacts(body: ImportIn, who: P):
        return await appts.import_contacts(who, [c.model_dump() for c in body.contacts])

    @r.get("/groups")
    async def list_groups(who: P):
        return await appts.list_groups(who)

    @r.post("/groups", status_code=201)
    async def save_group(body: GroupIn, who: P):
        return await appts.save_group(who, body.name, body.emails)

    @r.delete("/groups/{name}")
    async def delete_group(name: str, who: P):
        return await appts.delete_group(who, name)

    @r.delete("/groups/{name}/members")
    async def remove_group_members(name: str, body: MembersIn, who: P):
        return await appts.remove_group_members(who, name, body.emails)

    @r.delete("/contacts/{email}")
    async def remove_contact(email: str, who: P):
        return await appts.remove_contact(who, email)

    @r.get("/availability")
    async def availability(who: P, start: dt.datetime, end: dt.datetime, emails: Annotated[list[str], Query()] = [],
                           duration_minutes: int = 30, max_results: int = Query(3, ge=1, le=10)):
        return await appts.check_availability(who, emails, start, end, duration_minutes, max_results)

    @r.post("/reports/query")
    async def query(body: QueryIn, who: P):
        return await reports.query_readonly(who, body.sql)

    @r.get("/audit/logs")
    async def audit_logs(who: P, limit: int = Query(50, ge=1, le=200)):
        who.require("appointments:read")
        rows = await db.rw.fetch(
            "SELECT id, action, decision, detail, created_at FROM audit_log WHERE actor_user_id=$1 "
            "ORDER BY id DESC LIMIT $2", who.user_id, limit)
        return {"logs": [{**dict(x), "created_at": x["created_at"].isoformat()} for x in rows]}

    return r


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    async def _domain(_: Request, e: DomainError):
        return JSONResponse(e.as_dict(), status_code=e.http_status)


def create_app(db: Database | None = None, manage_db: bool = True) -> FastAPI:
    db = db or Database()
    settings = get_settings()
    worker = OutboxWorker(db, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if manage_db:
            await db.start()
        if settings.run_outbox_worker:
            worker.start()
        yield
        await worker.stop()
        if manage_db:
            await db.stop()

    app = FastAPI(title="MeetOps AI - REST API", version="1.0.0", lifespan=lifespan,
                  description="Dual-interface scheduling service. Same service layer is exposed via MCP at /mcp.")
    install_handlers(app)
    app.include_router(build_router(db))
    from .connectors import build_connector_router
    app.include_router(build_connector_router(db))

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/ready")
    async def ready():
        ok = await db.healthy()
        return JSONResponse({"status": "ready" if ok else "not_ready", "database": ok}, status_code=200 if ok else 503)

    return app
