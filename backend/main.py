"""Combined app for single-URL deployment (AWS ECS behind API Gateway): REST + /mcp + /agent/* + console UI.

In docker-compose the same code runs as THREE separate containers (api, mcp-server, agent);
here they are mounted together because most PaaS hosts expose one port per service."""
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from .agent.app import STATIC, build_agent_router
from .agent.llm import NvidiaLLM
from .api.app import build_router, install_handlers
from .api.connectors import build_auth_router, build_connector_router
from .core.config import get_settings
from .core.db import Database
from .mcp_server.server import BearerAuthMiddleware, build_mcp
from .services.notifications import OutboxWorker

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")


def create_combined_app(db: Database | None = None, llm=None) -> FastAPI:
    db = db or Database()
    settings = get_settings()
    llm = llm or NvidiaLLM(settings)
    mcp = build_mcp(db)
    mcp_asgi = mcp.streamable_http_app()
    worker = OutboxWorker(db, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.start()
        if settings.run_outbox_worker:
            worker.start()
        async with mcp.session_manager.run():
            yield
        await worker.stop()
        await db.stop()

    app = FastAPI(title="MeetOps AI", version="1.0.0", lifespan=lifespan,
                  description="Autonomous scheduling service. REST (this page), MCP at /mcp, agent at /agent/chat.")
    origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
    if origins:                                       # e.g. the Amplify-hosted UI calling this API cross-origin
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"], max_age=600)

    limit = int(os.getenv("PUBLIC_RATE_PER_MIN", "0"))   # per-IP cap on the costly LLM/voice endpoints (0 = off)
    hits: dict[str, deque] = {}

    @app.middleware("http")
    async def per_ip_limit(request: Request, call_next):
        if limit and request.method == "POST" and request.url.path in ("/agent/chat", "/agent/transcribe"):
            xff = request.headers.get("x-forwarded-for", "")
            ip = xff.split(",")[-1].strip() if xff else (request.client.host if request.client else "?")   # rightmost = added by the trusted proxy
            now = time.monotonic()
            q = hits.setdefault(ip, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= limit:
                return JSONResponse({"error": "rate_limited", "message": "Too many requests from your network; wait a minute."}, status_code=429)
            q.append(now)
            if len(hits) > 5000:
                hits.pop(next(iter(hits)))
        return await call_next(request)

    install_handlers(app)
    app.include_router(build_router(db))
    app.include_router(build_connector_router(db))
    app.include_router(build_auth_router(db))
    app.include_router(build_agent_router(db, llm))

    @app.get("/health")
    async def health():
        return {"status": "ok", "llm_configured": bool(settings.nvidia_api_key), "model": settings.nvidia_model}

    @app.get("/ready")
    async def ready():
        ok = await db.healthy()
        return JSONResponse({"status": "ready" if ok else "not_ready"}, status_code=200 if ok else 503)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/", BearerAuthMiddleware(mcp_asgi, db))     # serves POST /mcp (bearer-authenticated)
    return app


def app_factory() -> FastAPI:
    # MCP in the same process: agent talks to itself over HTTP unless MCP_URL says otherwise
    os.environ.setdefault("MCP_URL", f"http://127.0.0.1:{os.getenv('PORT', '8000')}/mcp")
    return create_combined_app()


if __name__ == "__main__":
    uvicorn.run("backend.main:app_factory", factory=True, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
