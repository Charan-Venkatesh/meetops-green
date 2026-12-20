"""Thin helper: an initialized MCP ClientSession that forwards the END USER's bearer token."""
from contextlib import asynccontextmanager

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


@asynccontextmanager
async def open_mcp(url: str, token: str):
    """Open an MCP client session to the server, forwarding the end user's bearer token."""
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=httpx.Timeout(30, connect=5)) as http:
        async with streamable_http_client(url, http_client=http) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                yield session
