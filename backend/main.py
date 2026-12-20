"""Combined app for single-URL deployment (AWS ECS behind API Gateway): REST + /mcp + /agent/* + console UI.

In docker-compose the same code runs as THREE separate containers (api, mcp-server, agent);
here they are mounted together because most PaaS hosts expose one port per service."""
import hmac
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
from .agent.executor import recover_stale_runs
from .agent.llm import NvidiaLLM
from .api.app import build_router, install_handlers
from .api.connectors import build_auth_router, build_connector_router
from .core.config import get_settings
from .core.db import Database
from .mcp_server.server import BearerAuthMiddleware, build_mcp
from .services.notifications import OutboxWorker

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")


def create_combined_app(db: Database | None = None, llm=None) -> FastAPI:
    """Single-process app: REST, MCP, agent and console, plus the rate-limit, demo and origin guards."""
    db = db or Database()
    settings = get_settings()
    llm = llm or NvidiaLLM(settings)
    mcp = build_mcp(db)
    mcp_asgi = mcp.streamable_http_app()
    worker = OutboxWorker(db, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Start the database, recover interrupted runs and start the outbox worker; stop them on shutdown."""
        await db.start()
        await recover_stale_runs(db)          # finish runs whose previous process was interrupted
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
        """Rate-limit unauthenticated and expensive POSTs per client IP."""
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

    # Shared demo accounts (for reviewers): switch off with DEMO_ENABLED=false, and cap the costly AI calls per UTC day.
    demo_enabled = os.getenv("DEMO_ENABLED", "true").lower() != "false"
    demo_cap = int(os.getenv("DEMO_DAILY_AGENT_CALLS", "0"))          # 0 = no cap
    demo_calls = {"day": "", "n": 0}

    @app.middleware("http")
    async def demo_guard(request: Request, call_next):
        """Refuse demo tokens when demos are switched off and enforce the daily demo agent quota."""
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer demo-") and request.url.path not in ("/health", "/ready"):
            if not demo_enabled:
                return JSONResponse({"error": "demo_disabled", "message": "Demo accounts are switched off. Sign in with your Gmail account."}, status_code=403)
            if demo_cap and request.method == "POST" and request.url.path in ("/agent/chat", "/agent/transcribe"):
                today = time.strftime("%Y-%m-%d", time.gmtime())
                if demo_calls["day"] != today:
                    demo_calls.update(day=today, n=0)
                if demo_calls["n"] >= demo_cap:
                    return JSONResponse({"error": "demo_quota", "message": "The shared demo reached its daily AI limit. Sign in with your Gmail account to keep going, or try again tomorrow."}, status_code=429)
                demo_calls["n"] += 1
        return await call_next(request)

    # Only traffic that came through API Gateway (it adds this secret header) may reach the app. The container itself is
    # publicly addressable, so without this anyone could skip the gateway and its rate limits. Added last = outermost.
    origin_secret = os.getenv("ORIGIN_SECRET", "")

    @app.middleware("http")
    async def origin_guard(request: Request, call_next):
        """Reject requests that did not come through API Gateway (missing origin secret), except health checks."""
        if origin_secret and request.url.path not in ("/health", "/ready"):
            peer = request.client.host if request.client else ""
            if peer not in ("127.0.0.1", "::1") and not hmac.compare_digest(request.headers.get("x-origin-secret", ""), origin_secret):
                return JSONResponse({"error": "forbidden", "message": "Use the public API address."}, status_code=403)
        return await call_next(request)

    install_handlers(app)
    app.include_router(build_router(db))
    app.include_router(build_connector_router(db))
    app.include_router(build_auth_router(db))
    app.include_router(build_agent_router(db, llm))

    @app.get("/health")
    async def health():
        """Liveness probe."""
        return {"status": "ok", "llm_configured": bool(settings.nvidia_api_key), "model": settings.nvidia_model}

    @app.get("/ready")
    async def ready():
        """Readiness probe: 200 only when the database answers."""
        ok = await db.healthy()
        return JSONResponse({"status": "ready" if ok else "not_ready"}, status_code=200 if ok else 503)

    @app.get("/")
    async def index():
        """Serve the web console."""
        return FileResponse(STATIC / "index.html")

    app.mount("/", BearerAuthMiddleware(mcp_asgi, db))     # serves POST /mcp (bearer-authenticated)
    return app


def app_factory() -> FastAPI:
    """Uvicorn factory: wires the agent to the in-process MCP endpoint and returns the combined app."""
    # MCP in the same process: agent talks to itself over HTTP unless MCP_URL says otherwise
    os.environ.setdefault("MCP_URL", f"http://127.0.0.1:{os.getenv('PORT', '8000')}/mcp")
    return create_combined_app()


if __name__ == "__main__":
    uvicorn.run("backend.main:app_factory", factory=True, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
