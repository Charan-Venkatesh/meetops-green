"""Connector endpoints (Gmail sign-in). The callback is a plain browser redirect from Google, so it is
authenticated by the HMAC-signed `state`, not a bearer header."""
import hmac
from typing import Annotated
from urllib.parse import quote

import httpx

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import RedirectResponse

from ..core.db import Database
from ..core.errors import DomainError
from ..security.auth import Principal, authenticate, extract_bearer
from ..services.gmail import GoogleConnector
from ..services.google_login import GoogleLogin


def build_connector_router(db: Database) -> APIRouter:
    """Routes for connecting and disconnecting Google (Gmail) for the signed-in user."""
    r, google = APIRouter(), GoogleConnector(db)

    async def principal(authorization: Annotated[str | None, Header()] = None) -> Principal:
        """Dependency: authenticate the bearer token."""
        return await authenticate(db, extract_bearer(authorization))
    P = Annotated[Principal, Depends(principal)]

    @r.get("/connectors")
    async def status(who: P):
        """Connection status of the user's Google account."""
        return {"google": await google.status(who.user_id)}

    @r.post("/connectors/google/start")
    async def start(who: P, response: Response):
        """Begin OAuth: returns the consent URL and binds the flow to this browser with a cookie."""
        url = google.auth_url(who.user_id, login_hint=None)
        state = url.split("state=")[1].split("&")[0].replace("%2E", ".")
        # bind the flow to THIS browser: the callback must present the same nonce (blocks login-CSRF)
        response.set_cookie("g_state", state.split(".")[2], max_age=600, httponly=True, samesite="lax",
                            secure=google.s.public_base_url.startswith("https"), path="/connectors/google")
        return {"url": url}

    @r.get("/connectors/google/callback", include_in_schema=False)
    async def callback(request: Request, code: str | None = Query(None), state: str | None = Query(None),
                       error: str | None = Query(None)):
        """OAuth redirect target: verifies state and cookie, stores the tokens, returns to the console."""
        def fail(msg: str) -> RedirectResponse:
            """Redirect to the console with an error message and clear the state cookie."""
            out = RedirectResponse("/#/connections?google=error&msg=" + quote(msg[:160]))
            out.delete_cookie("g_state", path="/connectors/google")
            return out
        if error or not code or not state:
            return RedirectResponse("/#/connections?google=denied")
        if not google.configured:
            return fail("Gmail connector is not configured")
        parts, cookie = state.split("."), request.cookies.get("g_state", "")
        if len(parts) != 4 or not hmac.compare_digest(parts[2], cookie):
            return fail("sign-in was not started from this browser; connect again from the console")
        try:
            await google.handle_callback(code, state)
        except DomainError as e:
            return fail(e.message)
        except (httpx.HTTPError, ValueError, KeyError):
            return fail("could not complete the Google sign-in; try again")
        out = RedirectResponse("/#/connections?google=connected")
        out.delete_cookie("g_state", path="/connectors/google")
        return out

    @r.delete("/connectors/google")
    async def disconnect(who: P):
        """Disconnect Google for the user."""
        return {"disconnected": await google.disconnect(who.user_id)}

    return r


def build_auth_router(db: Database) -> APIRouter:
    """Google sign-in (public) plus /me. The callback hands the new session token to the front end in the URL
    FRAGMENT (never sent to any server) and clears the browser-binding cookie."""
    from pydantic import BaseModel, Field
    from zoneinfo import ZoneInfo
    r, login = APIRouter(), GoogleLogin(db)
    COOKIE = "g_login"

    async def principal(authorization: Annotated[str | None, Header()] = None) -> Principal:
        """Dependency: authenticate the bearer token."""
        return await authenticate(db, extract_bearer(authorization))
    P = Annotated[Principal, Depends(principal)]

    def back(frag: str) -> RedirectResponse:
        """Redirect to the login page with a result fragment and clear the state cookie."""
        out = RedirectResponse(f"{login.s.frontend_url}/#/login?{frag}")
        out.delete_cookie(COOKIE, path="/auth/google")
        return out

    class TzIn(BaseModel):
        """Request body to set the user's time zone."""
        timezone: str = Field(min_length=1, max_length=64)

    @r.get("/auth/config")
    async def config():
        """Public sign-in configuration for the console."""
        return {"google": login.configured, "email_backend": login.s.email_backend}

    @r.get("/auth/google/login", include_in_schema=False)
    async def start():
        """Begin Google sign-in: sets a state cookie and redirects to Google."""
        if not login.configured:
            return back("error=" + quote("Google sign-in is not configured on this server yet"))
        url, nonce = login.login_url()
        out = RedirectResponse(url)
        out.set_cookie(COOKIE, nonce, max_age=600, httponly=True, samesite="lax",
                       secure=login.s.public_base_url.startswith("https"), path="/auth/google")
        return out

    @r.get("/auth/google/callback", include_in_schema=False)
    async def callback(request: Request, code: str | None = Query(None), state: str | None = Query(None),
                       error: str | None = Query(None)):
        """Google sign-in redirect target: verifies state and cookie, creates the session and returns to the console."""
        if error or not code or not state:
            return back("error=" + quote("Google sign-in was cancelled"))
        parts = state.split(".")
        if len(parts) != 4 or not hmac.compare_digest(parts[2], request.cookies.get(COOKIE, "")):
            return back("error=" + quote("Sign-in was not started from this browser; try again"))
        try:
            res = await login.complete(code, state)
        except DomainError as e:
            return back("error=" + quote(e.message[:160]))
        except (httpx.HTTPError, ValueError, KeyError):
            return back("error=" + quote("Could not complete the Google sign-in; try again"))
        if res["new"]:
            await login.welcome_mail(res["email"], res["name"], res["calendar"])
        return back(f"token={quote(res['token'])}&new={int(res['new'])}&gmail={int(bool(res.get('gmail')))}")

    @r.get("/me")
    async def me(who: P):
        """The signed-in user's profile and Calendar status."""
        return {"name": who.name, "email": who.email, "timezone": who.timezone,
                "calendar_connected": await login.calendar_connected(who.user_id),
                "calendar_events": await login.can_write_events(who.user_id),
                "google_account": bool(await db.rw.fetchval("SELECT self_registered FROM users WHERE id=$1", who.user_id))}

    @r.post("/me/timezone")
    async def set_tz(body: TzIn, who: P):
        """Change the user's time zone (must be a valid IANA name)."""
        try:
            ZoneInfo(body.timezone)
        except Exception:
            from ..core.errors import ValidationError
            raise ValidationError(f"unknown timezone '{body.timezone}'")
        await db.rw.execute("UPDATE users SET timezone=$2 WHERE id=$1 AND self_registered", who.user_id, body.timezone)
        return {"timezone": body.timezone}

    @r.delete("/me/calendar")
    async def drop_calendar(who: P):
        """Disconnect the user's Google Calendar."""
        return {"disconnected": await login.disconnect_calendar(who.user_id)}

    @r.post("/auth/logout")
    async def logout(who: P, authorization: Annotated[str | None, Header()] = None):
        """Delete the Google-login session token."""
        from ..security.auth import hash_token
        await db.rw.execute("DELETE FROM api_tokens WHERE token_hash=$1 AND label='google-login'",
                            hash_token(extract_bearer(authorization)))
        return {"logged_out": True}

    return r
