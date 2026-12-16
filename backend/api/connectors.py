"""Connector endpoints (Gmail sign-in). The callback is a plain browser redirect from Google, so it is
authenticated by the HMAC-signed `state`, not a bearer header."""
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query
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
    async def start(who: P):
        return {"url": google.auth_url(who.user_id, login_hint=None)}

    @r.get("/connectors/google/callback", include_in_schema=False)
    async def callback(code: str | None = Query(None), state: str | None = Query(None), error: str | None = Query(None)):
        if error or not code or not state:
            return RedirectResponse("/#/connections?google=denied")
        try:
            await google.handle_callback(code, state)
        except DomainError as e:
            return RedirectResponse("/#/connections?google=error&msg=" + __import__("urllib.parse").parse.quote(e.message[:160]))
        return RedirectResponse("/#/connections?google=connected")

    @r.delete("/connectors/google")
    async def disconnect(who: P):
        return {"disconnected": await google.disconnect(who.user_id)}

    return r
