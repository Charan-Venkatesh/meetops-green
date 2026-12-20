"""Gmail connector: a user signs in with Google once; invites for meetings THEY organise are then sent
from THEIR Gmail via the Gmail API (scope gmail.send only - the app can never read their mail).

* Refresh tokens are encrypted at rest (Fernet, key = CONNECTOR_SECRET_KEY).
* OAuth `state` is HMAC-signed and short-lived, so the callback cannot be forged or replayed for another user.
* If Gmail is not connected (or fails permanently) the outbox falls back to the SMTP relay."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
from email.message import EmailMessage

import httpx
from cryptography.fernet import Fernet, InvalidToken

from ..core.config import Settings, get_settings
from ..core.db import Database
from ..core.errors import AuthError, DomainError, ValidationError

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SCOPES = "openid email https://www.googleapis.com/auth/gmail.send"
STATE_TTL_S = 600
_token_cache: dict[int, tuple[str, float]] = {}      # user_id -> (access_token, expires_at)


class ConnectorError(DomainError):
    """A Google call failed (HTTP 502)."""
    http_status = 502
    code = "connector_error"


def _b64(b: bytes) -> str:
    """URL-safe base64 without padding."""
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class _Borrowed:
    """Async context manager that lends an already-open HTTP client without closing it."""
    def __init__(self, c: httpx.AsyncClient):
        self.c = c

    async def __aenter__(self):
        return self.c

    async def __aexit__(self, *a):
        return False


class GoogleConnector:
    """Per-user Google OAuth connection: signed state, encrypted refresh tokens and access-token refresh."""
    def __init__(self, db: Database, settings: Settings | None = None, http: httpx.AsyncClient | None = None):
        self.db, self.s = db, settings or get_settings()
        self._http = http

    # ---- configuration -------------------------------------------------
    @property
    def configured(self) -> bool:
        """True when the Google client id, secret and encryption key are all set."""
        return bool(self.s.google_client_id and self.s.google_client_secret and self.s.connector_secret_key)

    @property
    def redirect_uri(self) -> str:
        """The OAuth redirect URI registered with Google for this connector."""
        return f"{self.s.public_base_url}/connectors/google/callback"

    def _fernet(self) -> Fernet:
        """Fernet cipher derived from the connector secret, used to encrypt refresh tokens at rest."""
        # any long random secret works: the Fernet key is derived from it
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(self.s.connector_secret_key.encode()).digest()))

    def _client(self):
        """A fresh client per call, unless one was injected (tests); an injected client is never closed here."""
        if self._http is not None:
            return _Borrowed(self._http)
        return httpx.AsyncClient(timeout=15)

    def _state_key(self) -> bytes:
        """HMAC key for OAuth state, derived separately from the encryption key."""
        return hashlib.sha256(b"meetops-oauth-state:" + self.s.connector_secret_key.encode()).digest()   # separate from the Fernet key

    # ---- signed OAuth state -------------------------------------------
    def sign_state(self, user_id: int) -> str:
        """Create a tamper-proof, expiring OAuth state value for a user."""
        body = f"{user_id}.{int(time.time()) + STATE_TTL_S}.{secrets.token_urlsafe(8)}"
        sig = hmac.new(self._state_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{body}.{sig}"

    def verify_state(self, state: str) -> int:
        """Check an OAuth state's signature and expiry and return its user id."""
        try:
            uid, exp, nonce, sig = state.split(".")
            want = hmac.new(self._state_key(), f"{uid}.{exp}.{nonce}".encode(),
                            hashlib.sha256).hexdigest()[:32]
            if not hmac.compare_digest(sig, want) or int(exp) < time.time():
                raise ValueError
            return int(uid)
        except Exception:
            raise AuthError("invalid or expired sign-in state; start the connection again")

    def auth_url(self, user_id: int, login_hint: str | None = None) -> str:
        """Google consent-screen URL for this user."""
        if not self.configured:
            raise ValidationError("Gmail connector is not configured on the server "
                                  "(GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, CONNECTOR_SECRET_KEY)")
        q = {"client_id": self.s.google_client_id, "redirect_uri": self.redirect_uri, "response_type": "code",
             "scope": SCOPES, "access_type": "offline", "prompt": "consent", "state": self.sign_state(user_id),
             "include_granted_scopes": "true"}
        if login_hint:
            q["login_hint"] = login_hint
        return f"{AUTH_URL}?{urllib.parse.urlencode(q)}"

    # ---- OAuth callback -------------------------------------------------
    async def handle_callback(self, code: str, state: str) -> dict:
        """Exchange the authorization code for tokens and store the encrypted refresh token."""
        user_id = self.verify_state(state)
        async with self._client() as h:
            r = await h.post(TOKEN_URL, data={
                "code": code, "client_id": self.s.google_client_id, "client_secret": self.s.google_client_secret,
                "redirect_uri": self.redirect_uri, "grant_type": "authorization_code"})
        if r.status_code != 200:
            raise ConnectorError("Google rejected the sign-in code")
        tok = r.json()
        if "https://www.googleapis.com/auth/gmail.send" not in tok.get("scope", ""):
            raise ValidationError("Permission to send email was not granted")
        if not tok.get("refresh_token"):
            raise ConnectorError("Google did not return a refresh token; remove MeetOps from your Google account "
                                 "permissions and connect again")
        try:
            payload = json.loads(base64.urlsafe_b64decode(tok["id_token"].split(".")[1] + "=="))
            email = payload["email"].lower()
        except Exception:
            raise ConnectorError("could not read the Google account email")
        enc = self._fernet().encrypt(tok["refresh_token"].encode()).decode()
        await self.db.rw.execute(
            "INSERT INTO user_connectors(user_id, provider, account_email, refresh_token_enc, scopes) "
            "VALUES($1,'google',$2,$3,$4) ON CONFLICT (user_id, provider) DO UPDATE SET "
            "account_email=$2, refresh_token_enc=$3, scopes=$4, created_at=now()", user_id, email, enc, tok["scope"])
        _token_cache.pop(user_id, None)
        await self.db.rw.execute(
            "INSERT INTO audit_log(actor_user_id, action, decision, detail) VALUES($1,'connector.google.connect','allowed',$2::jsonb)",
            user_id, json.dumps({"account": email}))
        return {"user_id": user_id, "email": email}

    # ---- status / disconnect ------------------------------------------
    async def status(self, user_id: int) -> dict:
        """Whether Google is configured and connected for this user, and the linked account."""
        row = await self.db.rw.fetchrow(
            "SELECT account_email, created_at FROM user_connectors WHERE user_id=$1 AND provider='google'", user_id)
        return {"configured": self.configured, "connected": row is not None,
                "email": row["account_email"] if row else None, "redirect_uri": self.redirect_uri,
                "connected_at": row["created_at"].isoformat() if row else None}

    async def has(self, user_id: int) -> bool:
        """True if the user has a stored Google connection."""
        return self.configured and bool(await self.db.rw.fetchval(
            "SELECT 1 FROM user_connectors WHERE user_id=$1 AND provider='google'", user_id))

    async def disconnect(self, user_id: int) -> bool:
        """Delete the stored connection and cached token; returns whether one existed."""
        row = await self.db.rw.fetchrow(
            "DELETE FROM user_connectors WHERE user_id=$1 AND provider='google' RETURNING refresh_token_enc", user_id)
        _token_cache.pop(user_id, None)
        if row and self.configured:
            try:
                async with self._client() as h:       # best-effort revoke at Google
                    await h.post(REVOKE_URL, data={"token": self._fernet().decrypt(row["refresh_token_enc"].encode()).decode()})
            except Exception:
                pass
        await self.db.rw.execute(
            "INSERT INTO audit_log(actor_user_id, action, decision, detail) VALUES($1,'connector.google.disconnect','allowed','{}'::jsonb)",
            user_id)
        return row is not None

    # ---- sending ---------------------------------------------------------
    async def _access_token(self, user_id: int) -> tuple[str, str]:
        """Return a valid access token and account e-mail, refreshing from the stored refresh token when needed."""
        row = await self.db.rw.fetchrow(
            "SELECT account_email, refresh_token_enc FROM user_connectors WHERE user_id=$1 AND provider='google'", user_id)
        if not row:
            raise ConnectorError("Gmail is not connected for this user")
        cached = _token_cache.get(user_id)
        if cached and cached[1] > time.time() + 60:
            return cached[0], row["account_email"]
        try:
            refresh = self._fernet().decrypt(row["refresh_token_enc"].encode()).decode()
        except InvalidToken:
            raise ConnectorError("stored Gmail token cannot be decrypted (CONNECTOR_SECRET_KEY changed?)")
        async with self._client() as h:
            r = await h.post(TOKEN_URL, data={"client_id": self.s.google_client_id,
                                              "client_secret": self.s.google_client_secret,
                                              "refresh_token": refresh, "grant_type": "refresh_token"})
        if r.status_code != 200:
            if r.status_code in (400, 401) and "invalid_grant" in r.text:       # user revoked access
                await self.db.rw.execute("DELETE FROM user_connectors WHERE user_id=$1 AND provider='google'", user_id)
            raise ConnectorError(f"Gmail token refresh failed ({r.status_code})")
        j = r.json()
        _token_cache[user_id] = (j["access_token"], time.time() + int(j.get("expires_in", 3000)))
        return j["access_token"], row["account_email"]

    async def send(self, user_id: int, msg: EmailMessage, display_name: str | None = None) -> str:
        """Send `msg` from the user's own Gmail. Returns the sender address used."""
        token, account = await self._access_token(user_id)
        del msg["From"]
        msg["From"] = f"{display_name} <{account}>" if display_name else account
        raw = _b64(msg.as_bytes())
        async with self._client() as h:
            r = await h.post(SEND_URL, json={"raw": raw}, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 401:
            _token_cache.pop(user_id, None)
        if r.status_code != 200:
            raise ConnectorError(f"Gmail send failed ({r.status_code}): {r.text[:200]}")
        return account
