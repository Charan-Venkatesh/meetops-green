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


def build_connector_router(db: Database) -> APIRouter:
    r, google = APIRouter(), GoogleConnector(db)

    async def principal(authorization: Annotated[str | None, Header()] = None) -> Principal:
        return await authenticate(db, extract_bearer(authorization))
    P = Annotated[Principal, Depends(principal)]

    @r.get("/connectors")
    async def status(who: P):
        return {"google": await google.status(who.user_id)}

    @r.post("/connectors/google/start")
    async def start(who: P, response: Response):
        url = google.auth_url(who.user_id, login_hint=None)
        state = url.split("state=")[1].split("&")[0].replace("%2E", ".")
        # bind the flow to THIS browser: the callback must present the same nonce (blocks login-CSRF)
        response.set_cookie("g_state", state.split(".")[2], max_age=600, httponly=True, samesite="lax",
                            secure=google.s.public_base_url.startswith("https"), path="/connectors/google")
        return {"url": url}

    @r.get("/connectors/google/callback", include_in_schema=False)
    async def callback(request: Request, code: str | None = Query(None), state: str | None = Query(None),
                       error: str | None = Query(None)):
        def fail(msg: str) -> RedirectResponse:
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
        return {"disconnected": await google.disconnect(who.user_id)}

    return r
