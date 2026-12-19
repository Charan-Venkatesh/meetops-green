"""Calendar-only booking: when the organiser signed in with Google Calendar access, booking / rescheduling / cancelling
creates, moves and deletes a real event on THEIR calendar (Google emails the guests). Everyone else keeps email."""
import json

import httpx
import pytest

from backend.security.auth import authenticate
from backend.services import google_login as gl
from backend.services.appointments import AppointmentService
from backend.services.notifications import OutboxWorker
from backend.services.gmail import TOKEN_URL
from tests.conftest import at
from tests.test_google_login import CAL, FakeGoogle, settings


class FakeCalendar(FakeGoogle):
    """Google's token endpoint + Calendar events endpoint; records every call."""
    def __init__(self, fail=False, scopes=None, **kw):
        super().__init__(**kw)
        self.calls, self.fail, self.scopes, self.n = [], fail, scopes, 0

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == TOKEN_URL:
            r = super().handler(req)
            if self.scopes is not None and b"authorization_code" in req.content:
                body = r.json()
                body["scope"] = self.scopes
                return httpx.Response(200, json=body)
            return r
        if url.startswith(gl.EVENTS_URL):
            body = json.loads(req.content) if req.content else None
            self.calls.append((req.method, req.url.path.removeprefix("/calendar/v3/calendars/primary/events"), dict(req.url.params), body))
            if self.fail:
                return httpx.Response(500, json={})
            if req.method == "POST":
                self.n += 1
                return httpx.Response(200, json={"id": f"ev{self.n}"})
            if req.method == "PATCH":
                return httpx.Response(200, json={"id": req.url.path.rsplit("/", 1)[1]})
            return httpx.Response(204)
        return super().handler(req)


EVENTS = f"openid email {CAL} {gl.CAL_EVENTS}"


async def organiser(db, fake, s):
    login = gl.GoogleLogin(db, s, fake.client())
    res = await login.complete("code", login.sign_state(0))
    who = await authenticate(db, res["token"])
    svc = AppointmentService(db, s)
    svc.cal = login
    w = OutboxWorker(db, s)
    w.login = login
    return who, svc, w, res["user_id"]


@pytest.fixture(autouse=True)
async def _clean_connectors(db):
    gl._busy_token.clear()
    await db.rw.execute("DELETE FROM user_connectors")
    await db.rw.execute("DELETE FROM api_tokens WHERE label='google-login'")
    yield


async def test_login_asks_for_calendar_only_never_gmail():
    assert "gmail" not in gl.LOGIN_SCOPES and "calendar.events" in gl.LOGIN_SCOPES and "calendar.freebusy" in gl.LOGIN_SCOPES


async def test_book_reschedule_cancel_drive_one_calendar_event(db, rahul):
    fake, s = FakeCalendar(scopes=EVENTS), settings()
    who, svc, w, uid = await organiser(db, fake, s)
    await svc.add_contact(who, "Priya P", "priya@example.com")
    m = await svc.book(who, "Design review", at(1, 10), at(1, 10, 30), ["rahul@example.com", "priya@example.com"])
    assert await w.process_once() == 2                                     # two recipients, ONE event
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert len(posts) == 1 and posts[0][2]["sendUpdates"] == "all"
    body = posts[0][3]
    assert body["summary"] == "Design review" and {a["email"] for a in body["attendees"]} == {"rahul@example.com", "priya@example.com"}
    assert body["start"]["dateTime"].endswith("Z") and "meet.jit.si" in body["location"]

    await svc.reschedule(who, m["id"], at(1, 15), at(1, 15, 30))
    assert await w.process_once() == 2
    patch = [c for c in fake.calls if c[0] == "PATCH"]
    assert len(patch) == 1 and patch[0][1] == "/ev1" and patch[0][3]["start"]["dateTime"].startswith(at(1, 15).strftime("%Y-%m-%dT15:00"))

    await svc.cancel(who, m["id"], "clash")
    assert await w.process_once() == 2
    assert [c for c in fake.calls if c[0] == "DELETE"][0][1] == "/ev1"
    assert await db.rw.fetchval("SELECT count(*) FROM notification_outbox WHERE status<>'sent'") == 0   # nothing left to email


async def test_adding_and_removing_guests_updates_the_event(db, rahul):
    fake, s = FakeCalendar(scopes=EVENTS), settings()
    who, svc, w, _ = await organiser(db, fake, s)
    m = await svc.book(who, "Sync", at(2, 10), at(2, 10, 30), ["rahul@example.com"])
    await w.process_once()
    await svc.add_members(who, m["id"], ["priya@example.com"])
    await w.process_once()
    assert {a["email"] for a in [c for c in fake.calls if c[0] == "PATCH"][-1][3]["attendees"]} == {"rahul@example.com", "priya@example.com"}
    await svc.remove_members(who, m["id"], ["rahul@example.com"])
    await w.process_once()
    assert [a["email"] for a in [c for c in fake.calls if c[0] == "PATCH"][-1][3]["attendees"]] == ["priya@example.com"]


async def test_calendar_outage_retries_instead_of_losing_the_invite(db):
    fake, s = FakeCalendar(scopes=EVENTS, fail=True), settings()
    who, svc, w, _ = await organiser(db, fake, s)
    await svc.book(who, "Sync", at(2, 11), at(2, 11, 30), ["rahul@example.com"])
    await w.process_once()
    row = await db.rw.fetchrow("SELECT status, attempts, last_error FROM notification_outbox")
    assert row["status"] == "pending" and row["attempts"] == 1 and "Calendar" in row["last_error"]
    fake.fail = False
    await db.rw.execute("UPDATE notification_outbox SET next_attempt_at=now()")
    await w.process_once()
    assert await db.rw.fetchval("SELECT status FROM notification_outbox") == "sent"
    assert await db.rw.fetchval("SELECT gcal_event_id FROM meetings") == "ev1"


async def test_organiser_without_events_permission_falls_back_to_email(db):
    fake, s = FakeCalendar(scopes=f"openid email {CAL}"), settings()          # declined the calendar-events permission
    who, svc, w, uid = await organiser(db, fake, s)
    assert not await w.login.can_write_events(uid)
    await svc.book(who, "Sync", at(2, 12), at(2, 12, 30), ["rahul@example.com"])
    await w.process_once()
    assert fake.calls == []                                                   # Calendar never touched
    assert await db.rw.fetchval("SELECT gcal_event_id FROM meetings") is None
