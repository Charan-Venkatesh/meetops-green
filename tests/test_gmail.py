import base64
import json
import time
from email.message import EmailMessage

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.core.config import Settings
from backend.core.errors import AuthError
from backend.services import gmail as gm
from backend.services.appointments import AppointmentService
from backend.services.gmail import ConnectorError, GoogleConnector
from backend.services.notifications import OutboxWorker
from tests.conftest import at

SCOPE = "openid email https://www.googleapis.com/auth/gmail.send"


def settings():
    s = Settings()
    for k, v in dict(google_client_id="cid", google_client_secret="csecret", public_base_url="http://localhost:8000",
                     connector_secret_key=Fernet.generate_key().decode(), smtp_host="127.0.0.1", smtp_port=9).items():
        object.__setattr__(s, k, v)
    return s


class FakeGoogle:
    """Stands in for Google's token + Gmail endpoints."""
    def __init__(self, refresh_ok=True, send_status=200):
        self.sent, self.refresh_ok, self.send_status, self.calls = [], refresh_ok, send_status, []

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        self.calls.append(url)
        if url == gm.TOKEN_URL:
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            if form["grant_type"] == "authorization_code":
                idt = base64.urlsafe_b64encode(json.dumps({"email": "Alice.Real@gmail.com"}).encode()).decode().rstrip("=")
                return httpx.Response(200, json={"access_token": "at1", "refresh_token": "RT-SECRET", "expires_in": 3600,
                                                 "scope": SCOPE, "id_token": f"x.{idt}.y"})
            if not self.refresh_ok:
                return httpx.Response(400, text='{"error":"invalid_grant"}')
            return httpx.Response(200, json={"access_token": "at2", "expires_in": 3600})
        if url == gm.SEND_URL:
            if self.send_status == 200:
                self.sent.append((req.headers["authorization"], json.loads(req.content)["raw"]))
            return httpx.Response(self.send_status, json={"id": "m1"})
        return httpx.Response(200)

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture(autouse=True)
async def _clear(db):
    gm._token_cache.clear()
    await db.rw.execute("DELETE FROM user_connectors")
    yield


def decode_raw(raw: str) -> str:
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode(errors="replace")


async def connect(db, alice, fake, s=None):
    s = s or settings()
    g = GoogleConnector(db, s, fake.client())
    await g.handle_callback("code", g.sign_state(alice.user_id))
    return g, s


async def test_state_is_signed_and_expires(db):
    g = GoogleConnector(db, settings())
    assert g.verify_state(g.sign_state(7)) == 7
    with pytest.raises(AuthError):
        g.verify_state(g.sign_state(7).replace("7.", "8.", 1))           # tampered user id
    with pytest.raises(AuthError):
        g.verify_state("garbage")
    uid, _, nonce, _ = g.sign_state(7).split(".")
    import hmac, hashlib
    old = f"{uid}.{int(time.time()) - 5}.{nonce}"
    sig = hmac.new(g.s.connector_secret_key.encode(), old.encode(), hashlib.sha256).hexdigest()[:32]
    with pytest.raises(AuthError):
        g.verify_state(f"{old}.{sig}")                                     # correctly signed but expired


async def test_unconfigured_connector_refuses_to_start(db):
    s = Settings()
    object.__setattr__(s, "google_client_id", "")
    g = GoogleConnector(db, s)
    assert not g.configured and (await g.status(1))["configured"] is False
    with pytest.raises(Exception, match="not configured"):
        g.auth_url(1)


async def test_callback_stores_refresh_token_encrypted(db, alice):
    g, s = await connect(db, alice, FakeGoogle())
    st = await g.status(alice.user_id)
    assert st["connected"] and st["email"] == "alice.real@gmail.com"
    stored = await db.rw.fetchval("SELECT refresh_token_enc FROM user_connectors WHERE user_id=$1", alice.user_id)
    assert "RT-SECRET" not in stored and GoogleConnector(db, s)._fernet().decrypt(stored.encode()) == b"RT-SECRET"
    assert "client_id=cid" in g.auth_url(alice.user_id) and "gmail.send" in g.auth_url(alice.user_id)


async def test_send_goes_out_from_the_users_own_gmail(db, alice):
    fake = FakeGoogle()
    g, _ = await connect(db, alice, fake)
    msg = EmailMessage(); msg["To"] = "rahul@example.com"; msg["From"] = "noreply@meetops.local"; msg["Subject"] = "Hi"
    msg.set_content("hello")
    used = await g.send(alice.user_id, msg, "Alice Johnson")
    auth, raw = fake.sent[0]
    text = decode_raw(raw)
    assert used == "alice.real@gmail.com" and auth == "Bearer at2"
    assert "From: Alice Johnson <alice.real@gmail.com>" in text and "noreply@meetops.local" not in text


async def test_revoked_access_removes_connector_and_raises(db, alice):
    fake = FakeGoogle()
    g, _ = await connect(db, alice, fake)
    fake.refresh_ok = False
    with pytest.raises(ConnectorError):
        await g.send(alice.user_id, EmailMessage())
    assert not (await g.status(alice.user_id))["connected"]


async def test_disconnect_deletes_tokens(db, alice):
    g, _ = await connect(db, alice, FakeGoogle())
    assert await g.disconnect(alice.user_id) is True
    assert await db.rw.fetchval("SELECT count(*) FROM user_connectors") == 0


async def test_outbox_sends_via_gmail_when_organizer_connected_else_smtp(db, alice):
    fake = FakeGoogle()
    s = settings()
    g, _ = await connect(db, alice, fake, s)
    w = OutboxWorker(db, s)
    w.google = g
    svc = AppointmentService(db)
    await svc.book(alice, "Via Gmail", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await w.process_once()
    assert len(fake.sent) == 1 and "Via Gmail" in decode_raw(fake.sent[0][1])
    assert await db.rw.fetchval("SELECT status FROM notification_outbox") == "sent"
    await g.disconnect(alice.user_id)                                       # no connector -> SMTP (nothing listens: retry)
    await svc.book(alice, "Via SMTP", at(2, 10), at(2, 10, 30), ["rahul@example.com"])
    await w.process_once()
    assert len(fake.sent) == 1
    assert await db.rw.fetchval("SELECT count(*) FROM notification_outbox WHERE status='pending' AND attempts=1") == 1


async def test_gmail_failure_is_retried_not_lost(db, alice):
    fake = FakeGoogle(send_status=500)
    s = settings()
    g, _ = await connect(db, alice, fake, s)
    w = OutboxWorker(db, s); w.google = g
    await AppointmentService(db).book(alice, "Flaky", at(1, 10), at(1, 10, 30), ["rahul@example.com"])
    await w.process_once()
    row = await db.rw.fetchrow("SELECT status, attempts, last_error FROM notification_outbox")
    assert row["status"] == "pending" and row["attempts"] == 1 and "Gmail send failed" in row["last_error"]


async def test_callback_rejects_flow_not_started_in_this_browser(db, alice, monkeypatch):
    """Login-CSRF guard: a callback whose state nonce does not match the browser's cookie is refused."""
    from fastapi import FastAPI
    from backend.api import connectors
    monkeypatch.setattr(connectors, "GoogleConnector", lambda d: GoogleConnector(d, settings()))
    app = FastAPI()
    app.include_router(connectors.build_connector_router(db))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        h = {"Authorization": "Bearer demo-alice-token"}
        url = (await c.post("/connectors/google/start", headers=h)).json()["url"]
        state = dict(x.split("=", 1) for x in url.split("?", 1)[1].split("&"))["state"]
        # victim's browser: no cookie -> refused, nothing stored
        r = await c.get("/connectors/google/callback", params={"code": "x", "state": state}, follow_redirects=False)
        assert "google=error" in r.headers["location"]
        # attacker's cookie does not match a different state
        c.cookies.set("g_state", "wrong")
        r = await c.get("/connectors/google/callback", params={"code": "x", "state": state}, follow_redirects=False)
        assert "google=error" in r.headers["location"]
        assert await db.rw.fetchval("SELECT count(*) FROM user_connectors") == 0
