"""Sign in with Google + free/busy sync.

* The login proves the person owns the Google address (Google returns email_verified), so no separate
  "verify your email" step is needed; a welcome email is still sent to that address.
* Scopes are Calendar-only: openid email profile + calendar.freebusy (busy/free times, never event details) and
  calendar.events (create / move / delete the meetings MeetOps books; Google then sends the invitations). No Gmail access.
* The Google refresh token is stored encrypted (same Fernet scheme as the Gmail connector).
* The session is an ordinary MeetOps bearer token (only its SHA-256 hash is stored), so REST, MCP and the agent
  all treat a Google user exactly like a demo user."""
from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import secrets
import time
import urllib.parse
from email.message import EmailMessage

import httpx

from ..core.errors import AuthError, DomainError, ValidationError
from ..security.auth import hash_token
from .gmail import AUTH_URL, TOKEN_URL, ConnectorError, GoogleConnector

log = logging.getLogger("meetops.login")

GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"       # legacy: only honoured for people who already granted it
CAL_EVENTS = "https://www.googleapis.com/auth/calendar.events"
LOGIN_SCOPES = f"openid email profile https://www.googleapis.com/auth/calendar.freebusy {CAL_EVENTS}"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
SESSION_SCOPES = ["appointments:read", "appointments:write", "agent:use", "reports:read"]
MAX_SESSIONS = 5
_busy_token: dict[int, tuple[str, float]] = {}


class GoogleLogin(GoogleConnector):
    """Google sign-in and Calendar integration: logs users in, then reads free/busy and writes their events."""
    @property
    def redirect_uri(self) -> str:
        """The sign-in redirect URI registered with Google."""
        return f"{self.s.public_base_url}/auth/google/callback"

    def login_url(self) -> tuple[str, str]:
        """(url, nonce). The nonce is also set as a cookie so the callback can prove the same browser started it."""
        if not self.configured:
            raise ValidationError("Google sign-in is not configured on the server "
                                  "(GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, CONNECTOR_SECRET_KEY)")
        state = self.sign_state(0)
        q = {"client_id": self.s.google_client_id, "redirect_uri": self.redirect_uri, "response_type": "code",
             "scope": LOGIN_SCOPES, "access_type": "offline", "prompt": "consent", "state": state}
        return f"{AUTH_URL}?{urllib.parse.urlencode(q)}", state.split(".")[2]

    async def complete(self, code: str, state: str) -> dict:
        """Finish sign-in: verify state, exchange the code, create or update the user and return a session token."""
        self.verify_state(state)
        async with self._client() as h:
            r = await h.post(TOKEN_URL, data={
                "code": code, "client_id": self.s.google_client_id, "client_secret": self.s.google_client_secret,
                "redirect_uri": self.redirect_uri, "grant_type": "authorization_code"})
        if r.status_code != 200:
            raise ConnectorError("Google rejected the sign-in code")
        tok = r.json()
        try:        # the id_token came straight from Google's token endpoint over TLS with our client secret
            claims = json.loads(base64.urlsafe_b64decode(tok["id_token"].split(".")[1] + "=="))
            email = claims["email"].strip().lower()
        except Exception:
            raise ConnectorError("could not read your Google account")
        if claims.get("email_verified") is not True:
            raise AuthError("your Google email address is not verified")
        name = (claims.get("name") or email.split("@")[0])[:100]
        calendar = "https://www.googleapis.com/auth/calendar.freebusy" in tok.get("scope", "")
        async with self.db.rw.acquire() as c, c.transaction():
            row = await c.fetchrow("SELECT id, created_by, self_registered FROM users WHERE email=$1", email)
            if row and not row["self_registered"] and row["created_by"] is None:
                raise AuthError("that address belongs to a built-in demo account")
            if row is None:
                uid = await c.fetchval("INSERT INTO users(name, email, timezone, self_registered) VALUES($1,$2,'UTC',true) "
                                       "RETURNING id", name, email)
            else:
                uid = row["id"]
                if not row["self_registered"]:      # someone had added this person as a contact: they now own the account
                    await c.execute("UPDATE users SET name=$2, self_registered=true, removed_at=NULL, created_by=NULL WHERE id=$1",
                                    uid, name)
                    if row["created_by"]:
                        await c.execute("INSERT INTO user_links(owner_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING",
                                        row["created_by"], uid)
            session = "mo_" + secrets.token_urlsafe(32)
            await c.execute("INSERT INTO api_tokens(token_hash, user_id, scopes, label) VALUES($1,$2,$3,'google-login')",
                            hash_token(session), uid, SESSION_SCOPES)
            await c.execute("DELETE FROM api_tokens WHERE token_hash IN (SELECT token_hash FROM api_tokens WHERE user_id=$1 "
                            "AND label='google-login' ORDER BY created_at DESC OFFSET $2)", uid, MAX_SESSIONS)
            gmail = GMAIL_SEND in tok.get("scope", "")
            if tok.get("refresh_token") and (calendar or gmail):
                enc = self._fernet().encrypt(tok["refresh_token"].encode()).decode()
                for provider, allowed in (("google_login", calendar), ("google", gmail)):     # calendar sync / send invites as the user
                    if allowed:
                        await c.execute(
                            "INSERT INTO user_connectors(user_id, provider, account_email, refresh_token_enc, scopes) "
                            "VALUES($1,$5,$2,$3,$4) ON CONFLICT (user_id, provider) DO UPDATE SET "
                            "account_email=$2, refresh_token_enc=$3, scopes=$4, created_at=now()",
                            uid, email, enc, tok["scope"], provider)
            await c.execute("INSERT INTO audit_log(actor_user_id, action, decision, detail) VALUES($1,'auth.google.login','allowed',$2::jsonb)",
                            uid, json.dumps({"calendar": calendar, "gmail_send": gmail}))
        _busy_token.pop(uid, None)
        return {"user_id": uid, "email": email, "name": name, "token": session, "calendar": calendar, "gmail": gmail,
                "new": row is None}

    async def welcome_mail(self, email: str, name: str, calendar: bool) -> None:
        """Best-effort welcome email to the verified address (never blocks or fails the login)."""
        try:
            from .notifications import OutboxWorker
            msg = EmailMessage()
            msg["From"] = f"MeetOps AI <{self.s.resend_from or self.s.sender_email}>"
            msg["To"] = email
            msg["Subject"] = "You're signed in to MeetOps"
            msg.set_content(
                f"Hi {name},\n\nThis address ({email}) is now verified with MeetOps through your Google sign-in. "
                "Meeting invites, reschedules and cancellations organised by anyone who adds you will arrive here with the "
                "join link.\n" + ("Your Google Calendar busy/free times are used to find common free slots; event details are never read.\n"
                                  if calendar else "Calendar sync is off, so only MeetOps meetings count as busy.\n")
                + "\nYou can disconnect at any time from your Google account permissions.\n")
            await OutboxWorker(self.db, self.s)._send(msg)
        except Exception as e:
            log.warning("welcome mail to %s failed: %s", email, e)

    # ---- free / busy ---------------------------------------------------------------------------------------
    async def _calendar_token(self, user_id: int) -> str | None:
        """Cached Calendar access token for a user, or None if no Calendar access was granted."""
        cached = _busy_token.get(user_id)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        row = await self.db.rw.fetchrow(
            "SELECT refresh_token_enc FROM user_connectors WHERE user_id=$1 AND provider='google_login'", user_id)
        if not row:
            return None
        refresh = self._fernet().decrypt(row["refresh_token_enc"].encode()).decode()
        async with self._client() as h:
            r = await h.post(TOKEN_URL, data={"client_id": self.s.google_client_id, "client_secret": self.s.google_client_secret,
                                              "refresh_token": refresh, "grant_type": "refresh_token"})
        if r.status_code != 200:
            if r.status_code in (400, 401) and "invalid_grant" in r.text:      # the user revoked access
                await self.db.rw.execute("DELETE FROM user_connectors WHERE user_id=$1 AND provider='google_login'", user_id)
            return None
        j = r.json()
        _busy_token[user_id] = (j["access_token"], time.time() + int(j.get("expires_in", 3000)))
        return j["access_token"]

    async def busy(self, user_ids: list[int], start: dt.datetime, end: dt.datetime) -> dict[int, list[tuple[dt.datetime, dt.datetime]]]:
        """Google Calendar busy intervals per user who connected their calendar. Fails open: an outage never blocks booking."""
        if not self.configured or not user_ids:
            return {}
        have = await self.db.rw.fetch("SELECT user_id FROM user_connectors WHERE provider='google_login' AND user_id = ANY($1::int[])",
                                      user_ids)
        out: dict[int, list] = {}
        for r in have:
            uid = r["user_id"]
            try:
                token = await self._calendar_token(uid)
                if not token:
                    continue
                async with self._client() as h:
                    resp = await h.post(FREEBUSY_URL, headers={"Authorization": f"Bearer {token}"},
                                        json={"timeMin": start.isoformat(), "timeMax": end.isoformat(), "items": [{"id": "primary"}]})
                if resp.status_code == 401:
                    _busy_token.pop(uid, None)
                    continue
                if resp.status_code != 200:
                    continue
                items = resp.json().get("calendars", {}).get("primary", {}).get("busy", [])
                out[uid] = [(dt.datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                             dt.datetime.fromisoformat(b["end"].replace("Z", "+00:00"))) for b in items]
            except (httpx.HTTPError, ValueError, KeyError, DomainError) as e:
                log.warning("freebusy failed for user %s: %s", uid, e)
        return out

    # ---- calendar events (booking, rescheduling, cancelling on the organiser's own calendar) ------------------
    async def can_write_events(self, user_id: int) -> bool:
        """True when the user granted permission to create calendar events."""
        if not self.configured:
            return False
        sc = await self.db.rw.fetchval("SELECT scopes FROM user_connectors WHERE user_id=$1 AND provider='google_login'", user_id)
        return bool(sc) and CAL_EVENTS in sc

    @staticmethod
    def _event_body(m: dict, emails: list[str]) -> dict:
        """Build the Google Calendar event payload for a meeting."""
        utc = lambda d: d.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        return {"summary": m["title"],
                "description": f"Join: {m['join_url']}\n\nBooked with MeetOps.",
                "location": m["join_url"],
                "start": {"dateTime": utc(m["start_at"]), "timeZone": "UTC"},
                "end": {"dateTime": utc(m["end_at"]), "timeZone": "UTC"},
                "attendees": [{"email": e} for e in emails],
                "guestsCanModify": False, "guestsCanInviteOthers": False}

    async def sync_event(self, user_id: int, m: dict, emails: list[str]) -> str | None:
        """Push the CURRENT state of the meeting to the organiser's calendar. Returns the event id (None if cancelled
        and nothing existed). Raises ConnectorError on failure so the outbox retries."""
        token = await self._calendar_token(user_id)
        if not token:
            raise ConnectorError("Google Calendar access is not available for the organiser")
        h_ = {"Authorization": f"Bearer {token}"}
        ev, params = m.get("gcal_event_id"), {"sendUpdates": "all"}
        async with self._client() as h:
            if m["status"] == "cancelled":
                if not ev:
                    return None
                r = await h.delete(f"{EVENTS_URL}/{ev}", headers=h_, params=params)
                if r.status_code not in (200, 204, 404, 410):
                    raise ConnectorError(f"Google Calendar refused the cancellation ({r.status_code})")
                return ev
            body = self._event_body(m, emails)
            r = await (h.patch(f"{EVENTS_URL}/{ev}", headers=h_, params=params, json=body) if ev
                       else h.post(EVENTS_URL, headers=h_, params=params, json=body))
            if ev and r.status_code in (404, 410):          # event was deleted by the organiser in Google: recreate it
                r = await h.post(EVENTS_URL, headers=h_, params=params, json=body)
            if r.status_code == 401:
                _busy_token.pop(user_id, None)
            if r.status_code not in (200, 201):
                raise ConnectorError(f"Google Calendar refused the event ({r.status_code})")
            return r.json()["id"]

    async def calendar_connected(self, user_id: int) -> bool:
        """True if the user signed in with Google and granted Calendar access."""
        return bool(await self.db.rw.fetchval(
            "SELECT 1 FROM user_connectors WHERE user_id=$1 AND provider='google_login'", user_id))

    async def disconnect_calendar(self, user_id: int) -> bool:
        """Forget the user's Google Calendar connection and cached token."""
        row = await self.db.rw.fetchrow(
            "DELETE FROM user_connectors WHERE user_id=$1 AND provider='google_login' RETURNING refresh_token_enc", user_id)
        _busy_token.pop(user_id, None)
        if row and self.configured:
            try:
                async with self._client() as h:
                    await h.post("https://oauth2.googleapis.com/revoke",
                                 data={"token": self._fernet().decrypt(row["refresh_token_enc"].encode()).decode()})
            except Exception:
                pass
        return row is not None
