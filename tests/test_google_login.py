"""Google sign-in, privacy of signed-in people, Calendar free/busy in availability and booking, Resend backend."""
import base64
import json
from email.message import EmailMessage

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.core.config import Settings
from backend.core.errors import AuthError, ConflictError, NotFoundError
from backend.security.auth import authenticate
from backend.services import google_login as gl
from backend.services.appointments import AppointmentService
from backend.services.gmail import TOKEN_URL
from backend.services.notifications import OutboxWorker
from tests.conftest import at

CAL = "https://www.googleapis.com/auth/calendar.freebusy"


def settings(**kw):
    s = Settings()
    for k, v in dict(google_client_id="cid", google_client_secret="csecret", public_base_url="http://localhost:8000",
                     connector_secret_key=Fernet.generate_key().decode(), **kw).items():
        object.__setattr__(s, k, v)
    return s


class FakeGoogle:
    def __init__(self, email="Real.Person@gmail.com", verified=True, busy=()):
        self.email, self.verified, self.busy = email, verified, list(busy)

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == TOKEN_URL:
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            if form["grant_type"] == "authorization_code":
                claims = {"email": self.email, "email_verified": self.verified, "name": "Real Person"}
                idt = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
                return httpx.Response(200, json={"access_token": "a", "refresh_token": "RT", "expires_in": 3600,
                                                 "scope": f"openid email {CAL} {gl.GMAIL_SEND}", "id_token": f"x.{idt}.y"})
            return httpx.Response(200, json={"access_token": "a2", "expires_in": 3600})
        if url == gl.FREEBUSY_URL:
            return httpx.Response(200, json={"calendars": {"primary": {"busy": self.busy}}})
        return httpx.Response(404)

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture(autouse=True)
async def _clean(db):
    gl._busy_token.clear()
    await db.rw.execute("DELETE FROM user_connectors")
    await db.rw.execute("DELETE FROM api_tokens WHERE label='google-login'")
    yield


async def login_has_gmail(db, uid):
    return bool(await db.rw.fetchval("SELECT 1 FROM user_connectors WHERE user_id=$1 AND provider='google'", uid))


async def sign_in(db, fake, s=None):
    login = gl.GoogleLogin(db, s or settings(), fake.client())
    return login, await login.complete("code", login.sign_state(0))


async def test_google_login_creates_verified_user_with_working_session(db, alice):
    fake = FakeGoogle()
    _, res = await sign_in(db, fake)
    assert res["email"] == "real.person@gmail.com" and res["new"] and res["calendar"]
    who = await authenticate(db, res["token"])
    assert who.email == "real.person@gmail.com" and "appointments:write" in who.scopes
    stored = await db.rw.fetchval("SELECT refresh_token_enc FROM user_connectors WHERE user_id=$1", res["user_id"])
    assert stored != "RT" and stored.startswith("gAAAA")   # Fernet token, not the plaintext (a substring check on random base64 is flaky)
    assert res["gmail"] and await login_has_gmail(db, res["user_id"])        # invites will be sent AS this user


async def test_unverified_google_email_is_refused(db):
    with pytest.raises(AuthError):
        await sign_in(db, FakeGoogle(verified=False))


async def test_signed_in_people_stay_private_until_added(db, alice, rahul):
    _, res = await sign_in(db, FakeGoogle())
    svc = AppointmentService(db)
    with pytest.raises(NotFoundError):                                   # not in anyone's directory
        await svc.book(alice, "x", at(1, 10), at(1, 10, 30), ["real.person@gmail.com"])
    assert (await svc.find_members(alice, "real.person"))["count"] == 0
    c = await svc.add_contact(alice, "Real", "real.person@gmail.com")   # alice links them by email
    assert c["created"] and (await svc.list_contacts(alice))["count"] == 1
    m = await svc.book(alice, "Hello", at(1, 10), at(1, 10, 30), ["real.person@gmail.com"])
    assert m["status"] == "scheduled"
    with pytest.raises(NotFoundError):                                   # rahul still cannot see them
        await svc.book(rahul, "x", at(2, 10), at(2, 10, 30), ["real.person@gmail.com"])


async def test_google_calendar_busy_blocks_availability_and_booking(db, alice, monkeypatch):
    when = at(1, 10)
    busy = [{"start": when.astimezone(__import__("datetime").timezone.utc).isoformat(),
             "end": (when + __import__("datetime").timedelta(hours=1)).astimezone(__import__("datetime").timezone.utc).isoformat()}]
    fake = FakeGoogle(busy=busy)
    s = settings()
    login, res = await sign_in(db, fake, s)
    svc = AppointmentService(db, s)
    svc.cal = login
    await svc.add_contact(alice, "Real", "real.person@gmail.com")
    with pytest.raises(ConflictError) as e:
        await svc.book(alice, "Clash", at(1, 10), at(1, 10, 30), ["real.person@gmail.com"])
    assert "Google Calendar" in str(e.value.message)
    free = await svc.check_availability(alice, ["real.person@gmail.com"], at(1, 9), at(1, 13), 30, 10)
    starts = {x["start_local"][11:16] for x in free["free_slots"]}
    assert "10:00" not in starts and "10:30" not in starts and free["google_calendars_checked"] == 1
    ok = await svc.book(alice, "Later", at(1, 12), at(1, 12, 30), ["real.person@gmail.com"])
    assert ok["status"] == "scheduled"


async def test_resend_backend_posts_message_with_ics(monkeypatch, db):
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"], seen["body"] = req.headers["authorization"], json.loads(req.content)
        return httpx.Response(200, json={"id": "e1"})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    s = settings(email_backend="resend", resend_api_key="re_test", resend_from="MeetOps <invites@example.org>")
    msg = EmailMessage()
    msg["To"], msg["Subject"] = "anyone@example.com", "Hi"
    msg.set_content("hello")
    msg.add_attachment(b"BEGIN:VCALENDAR", maintype="text", subtype="calendar", filename="invite.ics")
    await OutboxWorker(db, s)._send(msg)
    assert seen["auth"] == "Bearer re_test" and seen["body"]["to"] == ["anyone@example.com"]
    assert seen["body"]["from"] == "MeetOps <invites@example.org>" and seen["body"]["attachments"][0]["filename"] == "invite.ics"
