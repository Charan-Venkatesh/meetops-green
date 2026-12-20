"""AppointmentService: the ONE place where scheduling rules live.
REST routers and MCP tools are thin adapters that call these methods."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import secrets
from zoneinfo import ZoneInfo

import asyncpg

from ..core.config import Settings, get_settings
from ..core.db import Database
from ..core.errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError, ValidationError
from ..security.auth import Principal
from .google_login import GoogleLogin
from .common import audited, jsonable, local_iso, to_utc

MAX_DURATION = dt.timedelta(hours=8)
MAX_ATTENDEES = 50
MAX_CONTACTS = int(os.getenv("MAX_CONTACTS", "20"))          # invitees one person may add
VISIBLE = ("""(CASE WHEN self_registered THEN (id = $2 OR id IN (SELECT user_id FROM user_links WHERE owner_id = $2))
                       ELSE (created_by IS NULL OR (created_by = $2 AND removed_at IS NULL)) END)""")   # who a caller may see
MAX_BULK = 200             # rows per bulk import / people per separate-meetings call
SLOT_LOCK_NS = 727001       # advisory-lock namespace for per-user slot serialization
WORK_START, WORK_END = 9, 18   # working hours (caller's timezone) for slot suggestions


def _norm_emails(emails: list[str] | None) -> list[str]:
    """Lower-case, validate and de-duplicate e-mail addresses, keeping the original order."""
    out, seen = [], set()
    for e in emails or []:
        e = (e or "").strip().lower()
        if "@" not in e or " " in e or len(e) > 254:
            raise ValidationError(f"invalid email '{e}'")
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out


class AppointmentService:
    """The single scheduling service behind both REST and MCP: booking, changes, members, contacts, groups."""
    def __init__(self, db: Database, settings: Settings | None = None):
        self.db = db
        self.s = settings or get_settings()
        self.cal = GoogleLogin(db, self.s)       # Google Calendar free/busy for people who signed in with Google

    # ------------------------------------------------------------------ helpers
    async def audit(self, user_id, action, decision, detail) -> None:
        """Write one audit_log row; failures are swallowed so auditing never breaks a request."""
        try:
            await self.db.rw.execute(
                "INSERT INTO audit_log(actor_user_id, action, decision, detail) VALUES($1,$2,$3,$4)",
                user_id, action, decision, jsonable(detail))
        except Exception:   # auditing must never break the request path
            pass

    @staticmethod
    def _new_join_url(base: str) -> str:
        """Create an unguessable meeting link under the configured base URL."""
        return f"{base.rstrip('/')}/meetops-{secrets.token_urlsafe(9)}"

    async def _resolve_users(self, c, emails: list[str], actor: Principal) -> list[asyncpg.Record]:
        """Look up the people for these e-mails that the caller may see (seeded users and their own contacts)."""
        # only seeded users and contacts the caller added are visible (other people's contacts stay private)
        rows = await c.fetch("SELECT id, name, email, timezone FROM users WHERE email = ANY($1::text[]) "
                             "AND "
                             + VISIBLE, emails, actor.user_id)
        missing = sorted(set(emails) - {r["email"] for r in rows})
        if missing:
            raise NotFoundError(f"no user found for: {', '.join(missing)}. Use find_members to look people up.",
                                missing=missing)
        return list(rows)

    async def _get_locked(self, c, meeting_id: int, actor: Principal, *, organizer_only: bool):
        """Load a meeting with a row lock; non-members get NotFound and, if required, non-organizers get PermissionDenied."""
        m = await c.fetchrow("SELECT * FROM meetings WHERE id=$1 FOR UPDATE", meeting_id)
        is_member = m is not None and await c.fetchval(
            "SELECT 1 FROM meeting_members WHERE meeting_id=$1 AND user_id=$2", meeting_id, actor.user_id)
        if m is None or not is_member:         # do not reveal existence to non-members
            raise NotFoundError(f"appointment {meeting_id} not found")
        if organizer_only and m["organizer_id"] != actor.user_id:
            raise PermissionDeniedError("only the organizer can modify this appointment")
        return m

    async def _members(self, c, meeting_id: int) -> list[dict]:
        """List a meeting's members with their roles."""
        rows = await c.fetch(
            "SELECT u.id, u.name, u.email, mm.role FROM meeting_members mm JOIN users u ON u.id=mm.user_id "
            "WHERE mm.meeting_id=$1 ORDER BY mm.role DESC, u.name", meeting_id)
        return [dict(r) for r in rows]

    def _view(self, m, members: list[dict], tz: str, **extra) -> dict:
        """Build the API representation of a meeting: UTC and local times, members and version."""
        return {
            "id": m["id"], "title": m["title"], "status": m["status"],
            "start_at": m["start_at"].isoformat(), "end_at": m["end_at"].isoformat(),
            "start_local": local_iso(m["start_at"], tz), "end_local": local_iso(m["end_at"], tz),
            "timezone": tz, "join_url": m["join_url"], "version": m["version"],
            "organizer_id": m["organizer_id"], "members": members, **extra,
        }

    @staticmethod
    async def _insert_slots(c, user_ids: list[int], meeting_id: int, start, end) -> None:
        """Block slots for every participant.

        1. Per-user transaction-scoped advisory locks, taken in sorted order => bookings that touch the same
           people are serialized and lock-ordered, so they cannot deadlock. (Sorting the INSERTs alone is NOT
           enough: a GiST exclusion constraint inserts its index tuple first and checks afterwards, so two
           concurrent inserts for the same user can wait on each other.)
        2. The exclusion constraint remains the final, authoritative guard against overlaps."""
        ordered = sorted(set(user_ids))
        for uid in ordered:
            await c.execute("SELECT pg_advisory_xact_lock($1, $2)", SLOT_LOCK_NS, uid)
        for uid in ordered:
            await c.execute(
                "INSERT INTO member_slots(user_id, meeting_id, slot) VALUES($1,$2,tstzrange($3,$4,'[)'))",
                uid, meeting_id, start, end)

    @staticmethod
    async def _enqueue(c, meeting_id: int, emails: list[str], kind: str, seq: int) -> None:
        """Add outbox rows for the recipients inside the caller's transaction, so the booking and its mail commit together."""
        for e in emails:
            await c.execute(
                "INSERT INTO notification_outbox(meeting_id, recipient_email, kind, ics_sequence) VALUES($1,$2,$3,$4)",
                meeting_id, e, kind, seq)

    def _validate_window(self, start: dt.datetime, end: dt.datetime) -> None:
        """Reject windows that end before they start, exceed eight hours or start in the past."""
        now = dt.datetime.now(dt.timezone.utc)
        if end <= start:
            raise ValidationError("end time must be after start time")
        if end - start > MAX_DURATION:
            raise ValidationError("meetings cannot be longer than 8 hours")
        if start < now - dt.timedelta(minutes=1):
            raise ValidationError("start time is in the past")

    async def _conflict(self, user_ids: list[int], start, end, tz: str) -> ConflictError:
        """Explain WHO is busy and offer alternatives (this is what makes the agent feel smart)."""
        async with self.db.rw.acquire() as c:
            busy = await c.fetch(
                "SELECT DISTINCT u.name, u.email FROM member_slots s JOIN users u ON u.id=s.user_id "
                "WHERE s.user_id = ANY($1::int[]) AND s.slot && tstzrange($2,$3,'[)')", user_ids, start, end)
            suggestions = await self._free_slots(c, user_ids, start, start + dt.timedelta(days=7),
                                                 int((end - start).total_seconds() // 60), tz, 3)
        names = ", ".join(r["name"] for r in busy) or "a participant"
        return ConflictError(f"time slot unavailable: {names} already has a meeting that overlaps.",
                             busy=[dict(r) for r in busy], suggested_slots=suggestions)

    # ------------------------------------------------------------------ availability
    async def _free_slots(self, c, user_ids: list[int], win_start, win_end, minutes: int,
                          tz_name: str, limit: int, extra_busy=()) -> list[dict]:
        """Find up to `limit` weekday working-hour slots of the given length that avoid everyone's busy time."""
        rows = await c.fetch(
            "SELECT lower(slot) AS s, upper(slot) AS e FROM member_slots "
            "WHERE user_id = ANY($1::int[]) AND slot && tstzrange($2,$3,'[)') ORDER BY 1", user_ids, win_start, win_end)
        busy = [(r["s"], r["e"]) for r in rows] + list(extra_busy)
        tz, step, dur = ZoneInfo(tz_name), dt.timedelta(minutes=15), dt.timedelta(minutes=minutes)
        now = dt.datetime.now(dt.timezone.utc)
        out: list[dict] = []
        day = win_start.astimezone(tz).date()
        while len(out) < limit and day <= win_end.astimezone(tz).date():
            if day.weekday() < 5:
                cur = dt.datetime(day.year, day.month, day.day, WORK_START, tzinfo=tz).astimezone(dt.timezone.utc)
                end_of_day = dt.datetime(day.year, day.month, day.day, WORK_END, tzinfo=tz).astimezone(dt.timezone.utc)
                while cur + dur <= end_of_day and len(out) < limit:
                    if cur >= max(now, win_start) and cur + dur <= win_end and \
                            not any(bs < cur + dur and cur < be for bs, be in busy):
                        out.append({"start_at": cur.isoformat(), "end_at": (cur + dur).isoformat(),
                                    "start_local": local_iso(cur, tz_name)})
                    cur += step
            day += dt.timedelta(days=1)
        return out

    @audited("availability.check")
    async def check_availability(self, actor: Principal, emails: list[str], window_start, window_end,
                                 duration_minutes: int = 30, max_results: int = 3) -> dict:
        """Suggest free slots for the listed people inside a window; read-only."""
        actor.require("appointments:read")
        if not 5 <= duration_minutes <= 480:
            raise ValidationError("duration_minutes must be between 5 and 480")
        ws, we = to_utc(window_start, actor.timezone), to_utc(window_end, actor.timezone)
        if we <= ws or we - ws > dt.timedelta(days=31):
            raise ValidationError("window must be positive and at most 31 days")
        async with self.db.rw.acquire() as c:
            users = await self._resolve_users(c, _norm_emails(emails) or [actor.email], actor)
            ids = sorted({u["id"] for u in users} | {actor.user_id})
        google = await self.cal.busy(ids, ws, we)           # Google Calendar busy times (outside the DB connection)
        async with self.db.rw.acquire() as c:
            slots = await self._free_slots(c, ids, ws, we, duration_minutes, actor.timezone, min(max_results, 10),
                                           [iv for ivs in google.values() for iv in ivs])
        return {"participants": [u["email"] for u in users], "duration_minutes": duration_minutes,
                "free_slots": slots, "google_calendars_checked": len(google),
                "note": "working hours 09:00-18:00 Mon-Fri in the caller's timezone"}

    # ------------------------------------------------------------------ commands
    @audited("appointment.book")
    async def book(self, actor: Principal, title: str, start_at, end_at, member_emails: list[str] | None = None,
                   idempotency_key: str | None = None, group: str | None = None) -> dict:
        """Book one meeting for everyone listed in member_emails and/or in the named contact group."""
        actor.require("appointments:write")
        if group:
            member_emails = list(member_emails or []) + await self._group_emails(actor, group)
        title = (title or "").strip()
        if not 1 <= len(title) <= 200:
            raise ValidationError("title must be 1-200 characters")
        start, end = to_utc(start_at, actor.timezone), to_utc(end_at, actor.timezone)
        self._validate_window(start, end)
        emails = [e for e in _norm_emails(member_emails) if e != actor.email.lower()]
        if len(emails) > MAX_ATTENDEES:
            raise ValidationError(f"at most {MAX_ATTENDEES} attendees")
        req_hash = hashlib.sha256(json.dumps([title, start.isoformat(), end.isoformat(), sorted(emails)]).encode()).hexdigest()
        participant_ids: list[int] = [actor.user_id]
        await self._check_google_busy(actor, emails, start, end)
        try:
            async with self.db.rw.acquire() as c, c.transaction():
                if idempotency_key:
                    fresh = await c.fetchval(
                        "INSERT INTO idempotency_keys(user_id,key,request_hash) VALUES($1,$2,$3) "
                        "ON CONFLICT DO NOTHING RETURNING 1", actor.user_id, idempotency_key, req_hash)
                    if not fresh:   # a concurrent twin waits here until the first tx commits
                        row = await c.fetchrow("SELECT request_hash, response FROM idempotency_keys "
                                               "WHERE user_id=$1 AND key=$2", actor.user_id, idempotency_key)
                        if row["request_hash"] != req_hash:
                            raise ConflictError("idempotency key was already used with a different request")
                        return {**row["response"], "idempotent_replay": True}
                attendees = await self._resolve_users(c, emails, actor) if emails else []
                participant_ids += [a["id"] for a in attendees]
                m = await c.fetchrow(
                    "INSERT INTO meetings(title, organizer_id, start_at, end_at, join_url) "
                    "VALUES($1,$2,$3,$4,$5) RETURNING *",
                    title, actor.user_id, start, end, self._new_join_url(self.s.jitsi_base_url))
                await c.execute("INSERT INTO meeting_members(meeting_id,user_id,role) VALUES($1,$2,'organizer')",
                                m["id"], actor.user_id)
                for a in attendees:
                    await c.execute("INSERT INTO meeting_members(meeting_id,user_id,role) VALUES($1,$2,'attendee')",
                                    m["id"], a["id"])
                await self._insert_slots(c, participant_ids, m["id"], start, end)      # <- exclusion constraint
                await self._enqueue(c, m["id"], [a["email"] for a in attendees], "invite", 0)
                result = self._view(m, await self._members(c, m["id"]), actor.timezone)
                if idempotency_key:
                    await c.execute("UPDATE idempotency_keys SET response=$3 WHERE user_id=$1 AND key=$2",
                                    actor.user_id, idempotency_key, jsonable(result))
                return result
        except asyncpg.exceptions.ExclusionViolationError:
            raise await self._conflict(participant_ids, start, end, actor.timezone)

    async def _check_google_busy(self, actor: Principal, emails: list[str], start, end) -> None:
        """Refuse a time when a participant's connected Google Calendar already shows them busy (fails open)."""
        rows = await self.db.rw.fetch(
            "SELECT id, name FROM users WHERE (id = $2 OR email = ANY($1::text[])) AND (id = $2 OR \n" + VISIBLE + ")",
            emails, actor.user_id)
        busy = await self.cal.busy([r["id"] for r in rows], start, end)
        names = [r["name"] for r in rows if any(s < end and start < e for s, e in busy.get(r["id"], []))]
        if names:
            raise ConflictError(f"{', '.join(names)} already busy in their Google Calendar at that time; "
                                "call check_availability for free slots", busy=names)

    @audited("appointment.reschedule")
    async def reschedule(self, actor: Principal, meeting_id: int, new_start, new_end,
                         expected_version: int | None = None) -> dict:
        """Move a meeting (organizer only): optimistic lock on expected_version, overlap rejected by the database, version bumped, update queued."""
        actor.require("appointments:write")
        start, end = to_utc(new_start, actor.timezone), to_utc(new_end, actor.timezone)
        self._validate_window(start, end)
        ids: list[int] = [actor.user_id]
        try:
            async with self.db.rw.acquire() as c, c.transaction():
                m = await self._get_locked(c, meeting_id, actor, organizer_only=True)
                if m["status"] != "scheduled":
                    raise ConflictError("cannot reschedule a cancelled appointment")
                if expected_version is not None and expected_version != m["version"]:
                    raise ConflictError("appointment was modified by someone else; reload and retry",
                                        current_version=m["version"])
                members = await self._members(c, meeting_id)
                ids = [x["id"] for x in members]
                await c.execute("DELETE FROM member_slots WHERE meeting_id=$1", meeting_id)
                await self._insert_slots(c, ids, meeting_id, start, end)   # conflict => whole tx rolls back
                m = await c.fetchrow(
                    "UPDATE meetings SET start_at=$2, end_at=$3, version=version+1, updated_at=now() "
                    "WHERE id=$1 RETURNING *", meeting_id, start, end)
                await self._enqueue(c, meeting_id, [x["email"] for x in members if x["role"] != "organizer"],
                                    "update", m["version"])
                return self._view(m, members, actor.timezone)
        except asyncpg.exceptions.ExclusionViolationError:
            raise await self._conflict(ids, start, end, actor.timezone)

    @audited("appointment.cancel")
    async def cancel(self, actor: Principal, meeting_id: int, reason: str | None = None) -> dict:
        """Cancel a meeting (organizer only), free every member's time and queue cancellations; repeating it is harmless."""
        actor.require("appointments:write")
        async with self.db.rw.acquire() as c, c.transaction():
            m = await self._get_locked(c, meeting_id, actor, organizer_only=True)
            members = await self._members(c, meeting_id)
            if m["status"] == "cancelled":
                return self._view(m, members, actor.timezone, already_cancelled=True)
            await c.execute("DELETE FROM member_slots WHERE meeting_id=$1", meeting_id)   # frees the slot
            m = await c.fetchrow(
                "UPDATE meetings SET status='cancelled', cancel_reason=$2, version=version+1, updated_at=now() "
                "WHERE id=$1 RETURNING *", meeting_id, (reason or "")[:500] or None)
            await self._enqueue(c, meeting_id, [x["email"] for x in members if x["role"] != "organizer"],
                                "cancel", m["version"])
            return self._view(m, members, actor.timezone)

    @audited("appointment.add_members")
    async def add_members(self, actor: Principal, meeting_id: int, emails: list[str]) -> dict:
        """Add people to an existing meeting; fails as a whole if anyone is busy."""
        actor.require("appointments:write")
        emails = _norm_emails(emails)
        if not emails:
            raise ValidationError("provide at least one email")
        new_ids: list[int] = []
        start = end = None
        try:
            async with self.db.rw.acquire() as c, c.transaction():
                m = await self._get_locked(c, meeting_id, actor, organizer_only=True)
                if m["status"] != "scheduled":
                    raise ConflictError("cannot add members to a cancelled appointment")
                start, end = m["start_at"], m["end_at"]
                existing = {x["email"] for x in await self._members(c, meeting_id)}
                users = [u for u in await self._resolve_users(c, emails, actor) if u["email"] not in existing]
                new_ids = [u["id"] for u in users]
                for u in users:
                    await c.execute("INSERT INTO meeting_members(meeting_id,user_id,role) VALUES($1,$2,'attendee')",
                                    meeting_id, u["id"])
                await self._insert_slots(c, new_ids, meeting_id, start, end)
                if users:       # bump the version so the Google Calendar event (and iCalendar SEQUENCE) picks up the new guests
                    m = await c.fetchrow("UPDATE meetings SET version=version+1, updated_at=now() WHERE id=$1 RETURNING *", meeting_id)
                await self._enqueue(c, meeting_id, [u["email"] for u in users], "invite", m["version"])
                return self._view(m, await self._members(c, meeting_id), actor.timezone,
                                  added=[u["email"] for u in users],
                                  already_members=sorted(set(emails) & existing))
        except asyncpg.exceptions.ExclusionViolationError:
            raise await self._conflict(new_ids, start, end, actor.timezone)

    @audited("appointment.remove_members")
    async def remove_members(self, actor: Principal, meeting_id: int, emails: list[str]) -> dict:
        """Remove people from a meeting (the organizer cannot be removed) and notify them."""
        actor.require("appointments:write")
        emails = _norm_emails(emails)
        if not emails:
            raise ValidationError("provide at least one email")
        async with self.db.rw.acquire() as c, c.transaction():
            m = await self._get_locked(c, meeting_id, actor, organizer_only=True)
            if m["status"] != "scheduled":
                raise ConflictError("cannot remove members from a cancelled appointment")
            members = {x["email"]: x for x in await self._members(c, meeting_id)}
            if actor.email.lower() in emails:
                raise ValidationError("the organizer cannot be removed; cancel the appointment instead")
            unknown = [e for e in emails if e not in members]
            if unknown:
                raise NotFoundError(f"not a member of this appointment: {', '.join(unknown)}", not_members=unknown)
            for e in emails:
                await c.execute("DELETE FROM member_slots WHERE meeting_id=$1 AND user_id=$2", meeting_id, members[e]["id"])
                await c.execute("DELETE FROM meeting_members WHERE meeting_id=$1 AND user_id=$2", meeting_id, members[e]["id"])
            m = await c.fetchrow("UPDATE meetings SET version=version+1, updated_at=now() WHERE id=$1 RETURNING *", meeting_id)
            await self._enqueue(c, meeting_id, emails, "cancel", m["version"])
            return self._view(m, await self._members(c, meeting_id), actor.timezone, removed=emails)

    # ------------------------------------------------------------------ queries
    @audited("appointment.get")
    async def get(self, actor: Principal, meeting_id: int) -> dict:
        """Return one meeting the caller belongs to."""
        actor.require("appointments:read")
        async with self.db.rw.acquire() as c:
            m = await c.fetchrow(
                "SELECT m.* FROM meetings m JOIN meeting_members mm ON mm.meeting_id=m.id "
                "WHERE m.id=$1 AND mm.user_id=$2", meeting_id, actor.user_id)
            if m is None:
                raise NotFoundError(f"appointment {meeting_id} not found")
            return self._view(m, await self._members(c, meeting_id), actor.timezone)

    @audited("appointment.list")
    async def list(self, actor: Principal, window_start=None, window_end=None, status: str | None = None,
                   limit: int = 50) -> dict:
        """List the caller's meetings, optionally filtered by time window and status."""
        actor.require("appointments:read")
        if status not in (None, "scheduled", "cancelled"):
            raise ValidationError("status must be 'scheduled' or 'cancelled'")
        ws = to_utc(window_start, actor.timezone) if window_start else None
        we = to_utc(window_end, actor.timezone) if window_end else None
        limit = max(1, min(int(limit), 200))
        async with self.db.rw.acquire() as c:
            rows = await c.fetch(
                "SELECT m.* FROM meetings m JOIN meeting_members mm ON mm.meeting_id=m.id "
                "WHERE mm.user_id=$1 AND ($2::timestamptz IS NULL OR m.end_at > $2) "
                "AND ($3::timestamptz IS NULL OR m.start_at < $3) AND ($4::text IS NULL OR m.status = $4) "
                "ORDER BY m.start_at LIMIT $5", actor.user_id, ws, we, status, limit)
            items = [self._view(r, await self._members(c, r["id"]), actor.timezone) for r in rows]
        return {"count": len(items), "appointments": items}

    @audited("members.find")
    async def find_members(self, actor: Principal, query: str) -> dict:
        """Search the people the caller may book by name or e-mail fragment."""
        actor.require("appointments:read")
        q = (query or "").strip()
        if not 1 <= len(q) <= 100:
            raise ValidationError("query must be 1-100 characters")
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = await self.db.rw.fetch(      # seeded users + contacts THIS caller added (others' contacts stay private)
            "SELECT id, name, email, timezone FROM users WHERE (name ILIKE $1 OR email ILIKE $1) "
            "AND " + VISIBLE + " ORDER BY name LIMIT 10", like, actor.user_id)
        return {"count": len(rows), "members": [dict(r) for r in rows]}

    # ------------------------------------------------------------------ contacts (invitees a person adds, max 20)
    @audited("contact.add")
    async def add_contact(self, actor: Principal, name: str, email: str, timezone: str | None = None) -> dict:
        """Add (or return) an invitee by email so they can be booked. Max MAX_CONTACTS per person."""
        actor.require("appointments:write")
        name = (name or "").strip()
        if not 1 <= len(name) <= 100:
            raise ValidationError("name must be 1-100 characters")
        (addr,) = _norm_emails([email])
        tz = (timezone or actor.timezone).strip()
        try:
            ZoneInfo(tz)
        except Exception:
            raise ValidationError(f"unknown timezone '{tz}'")
        async with self.db.rw.acquire() as c, c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock($1, $2)", SLOT_LOCK_NS + 1, actor.user_id)
            row = await c.fetchrow("SELECT id, name, email, timezone, created_by, removed_at, self_registered FROM users WHERE email=$1", addr)
            if row and row["self_registered"]:        # a person who signed in themselves: link them, never edit them
                if row["id"] == actor.user_id:
                    raise ValidationError("that is your own account")
                if await c.fetchval("SELECT 1 FROM user_links WHERE owner_id=$1 AND user_id=$2", actor.user_id, row["id"]):
                    return {"id": row["id"], "name": row["name"], "email": row["email"], "timezone": row["timezone"],
                            "created": False}
                used = await self._contact_count(c, actor.user_id)
                if used >= MAX_CONTACTS:
                    raise ConflictError(f"contact limit reached ({MAX_CONTACTS}); remove one first", limit=MAX_CONTACTS)
                await c.execute("INSERT INTO user_links(owner_id, user_id) VALUES($1,$2)", actor.user_id, row["id"])
                return {"id": row["id"], "name": row["name"], "email": row["email"], "timezone": row["timezone"],
                        "created": True, "remaining": MAX_CONTACTS - used - 1}
            if row and row["created_by"] not in (None, actor.user_id):
                # someone else's contact: do not reveal it; it is not usable by this caller
                raise NotFoundError("that email belongs to another account and cannot be added", missing=[addr])
            if row and row["removed_at"] is None:
                return {"id": row["id"], "name": row["name"], "email": row["email"], "timezone": row["timezone"],
                        "created": False}
            used = await self._contact_count(c, actor.user_id)
            if used >= MAX_CONTACTS:
                raise ConflictError(f"contact limit reached ({MAX_CONTACTS}); remove one first", limit=MAX_CONTACTS)
            if row:        # re-adding a contact this person removed earlier
                uid = row["id"]
                await c.execute("UPDATE users SET name=$2, timezone=$3, removed_at=NULL WHERE id=$1", uid, name, tz)
            else:
                uid = await c.fetchval(
                    "INSERT INTO users(name, email, timezone, created_by) VALUES($1,$2,$3,$4) RETURNING id",
                    name, addr, tz, actor.user_id)
        return {"id": uid, "name": name, "email": addr, "timezone": tz, "created": True,
                "remaining": MAX_CONTACTS - used - 1}

    @staticmethod
    async def _contact_count(c, user_id: int) -> int:
        """Number of contacts the caller has (created contacts plus linked users)."""
        return await c.fetchval("SELECT (SELECT count(*) FROM users WHERE created_by=$1 AND removed_at IS NULL AND NOT self_registered)"
                                " + (SELECT count(*) FROM user_links WHERE owner_id=$1)", user_id)

    async def list_contacts(self, actor: Principal) -> dict:
        """The caller's contacts."""
        actor.require("appointments:read")
        rows = await self.db.rw.fetch(
            "SELECT id, name, email, timezone FROM users WHERE (created_by=$1 AND removed_at IS NULL AND NOT self_registered) "
            "OR id IN (SELECT user_id FROM user_links WHERE owner_id=$1) ORDER BY name", actor.user_id)
        return {"count": len(rows), "limit": MAX_CONTACTS, "contacts": [dict(r) for r in rows]}

    @audited("contact.remove")
    async def remove_contact(self, actor: Principal, email: str) -> dict:
        """Remove a contact the caller added or linked."""
        actor.require("appointments:write")
        (addr,) = _norm_emails([email])
        async with self.db.rw.acquire() as c, c.transaction():
            linked = await c.fetchval("SELECT u.id FROM users u JOIN user_links l ON l.user_id=u.id "
                                      "WHERE u.email=$1 AND l.owner_id=$2", addr, actor.user_id)
            if linked:
                await c.execute("DELETE FROM user_links WHERE owner_id=$1 AND user_id=$2", actor.user_id, linked)
                return {"removed": addr}
            row = await c.fetchrow("SELECT id FROM users WHERE email=$1 AND created_by=$2 AND removed_at IS NULL", addr, actor.user_id)
            if not row:
                raise NotFoundError(f"no contact {addr}", missing=[addr])
            busy = await c.fetchval(
                "SELECT count(*) FROM meeting_members mm JOIN meetings m ON m.id=mm.meeting_id "
                "WHERE mm.user_id=$1 AND m.status='scheduled' AND m.end_at > now()", row["id"])
            if busy:
                raise ConflictError("contact has upcoming meetings; cancel or remove them from those first")
            await c.execute("UPDATE users SET removed_at=now() WHERE id=$1", row["id"])   # hidden, history kept
        return {"removed": addr}

    # ------------------------------------------------------------------ bulk import, groups, separate meetings
    @audited("contact.import")
    async def import_contacts(self, actor: Principal, contacts: list[dict]) -> dict:
        """Add many people at once. Each row: {name, email, timezone?}. Bad rows are reported, not fatal."""
        actor.require("appointments:write")
        if not contacts or len(contacts) > MAX_BULK:
            raise ValidationError(f"send between 1 and {MAX_BULK} contacts")
        added, existing, failed = [], [], []
        for row in contacts:
            email = str((row or {}).get("email", "")).strip().lower()
            try:
                r = await self.add_contact(actor, str((row or {}).get("name", "")).strip() or email.split("@")[0],
                                           email, (row or {}).get("timezone"))
                (added if r.get("created") else existing).append(r["email"])
            except DomainError as e:
                failed.append({"email": email, "reason": e.message})
                if e.code == "conflict":      # contact limit reached: stop, the rest cannot fit either
                    break
        return {"added": added, "already_contacts": existing, "failed": failed,
                "summary": f"{len(added)} added, {len(existing)} already present, {len(failed)} failed"}

    @staticmethod
    def _group_name(name: str) -> str:
        """Validate and trim a group name (1 to 80 characters)."""
        name = (name or "").strip()
        if not 1 <= len(name) <= 80:
            raise ValidationError("group name must be 1-80 characters")
        return name

    async def _group_id(self, c, actor: Principal, name: str) -> int:
        """Id of the caller's group with this name (case-insensitive) or NotFound."""
        gid = await c.fetchval("SELECT id FROM contact_groups WHERE owner_id=$1 AND lower(name)=lower($2)",
                               actor.user_id, self._group_name(name))
        if gid is None:
            raise NotFoundError(f"no group named '{name}'", missing=[name])
        return gid

    async def _group_emails(self, actor: Principal, name: str) -> list[str]:
        """E-mail addresses of a group's members."""
        async with self.db.rw.acquire() as c:
            gid = await self._group_id(c, actor, name)
            rows = await c.fetch("SELECT u.email FROM contact_group_members g JOIN users u ON u.id=g.user_id "
                                 "WHERE g.group_id=$1 AND u.removed_at IS NULL ORDER BY u.name", gid)
        if not rows:
            raise ValidationError(f"group '{name}' has no members")
        return [r["email"] for r in rows]

    @audited("group.save")
    async def save_group(self, actor: Principal, name: str, emails: list[str]) -> dict:
        """Create the group if needed and add these people (they must be the caller's contacts or seeded users)."""
        actor.require("appointments:write")
        name = self._group_name(name)
        addrs = [e for e in _norm_emails(emails) if e != actor.email.lower()]
        if len(addrs) > MAX_ATTENDEES:
            raise ValidationError(f"at most {MAX_ATTENDEES} people per group")
        async with self.db.rw.acquire() as c, c.transaction():
            users = await self._resolve_users(c, addrs, actor) if addrs else []
            gid = await c.fetchval(
                "INSERT INTO contact_groups(owner_id, name) VALUES($1,$2) ON CONFLICT (owner_id, lower(name)) "
                "DO UPDATE SET name=EXCLUDED.name RETURNING id", actor.user_id, name)
            for u in users:
                await c.execute("INSERT INTO contact_group_members VALUES($1,$2) ON CONFLICT DO NOTHING", gid, u["id"])
            total = await c.fetchval("SELECT count(*) FROM contact_group_members WHERE group_id=$1", gid)
        return {"id": gid, "name": name, "members_added": [u["email"] for u in users], "member_count": total}

    @audited("group.remove_members")
    async def remove_group_members(self, actor: Principal, name: str, emails: list[str]) -> dict:
        """Remove contacts from a named group."""
        actor.require("appointments:write")
        addrs = _norm_emails(emails)
        async with self.db.rw.acquire() as c, c.transaction():
            gid = await self._group_id(c, actor, name)
            await c.execute("DELETE FROM contact_group_members WHERE group_id=$1 AND user_id IN "
                            "(SELECT id FROM users WHERE email = ANY($2::text[]))", gid, addrs)
            total = await c.fetchval("SELECT count(*) FROM contact_group_members WHERE group_id=$1", gid)
        return {"group": name, "removed": addrs, "member_count": total}

    @audited("group.delete")
    async def delete_group(self, actor: Principal, name: str) -> dict:
        """Delete a named group (its members stay as contacts)."""
        actor.require("appointments:write")
        async with self.db.rw.acquire() as c, c.transaction():
            gid = await self._group_id(c, actor, name)
            await c.execute("DELETE FROM contact_groups WHERE id=$1", gid)
        return {"deleted": name}

    async def list_groups(self, actor: Principal) -> dict:
        """The caller's groups with their members."""
        actor.require("appointments:read")
        rows = await self.db.rw.fetch(
            "SELECT g.id, g.name, coalesce(json_agg(json_build_object('name',u.name,'email',u.email) ORDER BY u.name) "
            "FILTER (WHERE u.id IS NOT NULL AND u.removed_at IS NULL), '[]') AS members "
            "FROM contact_groups g LEFT JOIN contact_group_members m ON m.group_id=g.id "
            "LEFT JOIN users u ON u.id=m.user_id WHERE g.owner_id=$1 GROUP BY g.id ORDER BY g.name", actor.user_id)
        out = []
        for r in rows:
            members = json.loads(r["members"]) if isinstance(r["members"], str) else r["members"]
            out.append({"id": r["id"], "name": r["name"], "members": members, "member_count": len(members)})
        return {"count": len(out), "groups": out}

    @audited("appointment.book_separately")
    async def book_separately(self, actor: Principal, title: str, start_at, end_at,
                              emails: list[str] | None = None, group: str | None = None) -> dict:
        """One separate meeting (own link, own invite) per person, scheduled BACK-TO-BACK: the first starts at
        start_at, each lasts end_at-start_at, the next starts when the previous ends (you cannot be in two at once)."""
        actor.require("appointments:write")
        addrs = list(_norm_emails(emails))
        if group:
            addrs += await self._group_emails(actor, group)
        addrs = [e for i, e in enumerate(addrs) if e != actor.email.lower() and e not in addrs[:i]]
        if not addrs or len(addrs) > MAX_BULK:
            raise ValidationError(f"give between 1 and {MAX_BULK} people (emails or a group)")
        start, end = to_utc(start_at, actor.timezone), to_utc(end_at, actor.timezone)
        self._validate_window(start, end)
        length = end - start
        booked, failed = [], []
        for i, addr in enumerate(addrs):
            s = start + i * length
            try:
                m = await self.book(actor, f"{title}", s, s + length, [addr])
                booked.append({"email": addr, "id": m["id"], "start_at": m["start_at"], "join_url": m["join_url"]})
            except DomainError as e:
                failed.append({"email": addr, "reason": e.message})
        return {"booked": booked, "failed": failed, "summary": f"{len(booked)} booked, {len(failed)} failed"}
