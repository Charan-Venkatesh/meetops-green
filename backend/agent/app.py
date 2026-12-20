"""Agent runtime HTTP interface: /agent/chat, /agent/sessions, /agent/runs/{id} (+ static console)."""

import asyncio
import logging
import pathlib
import time
import uuid
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from ..api.app import install_handlers
from ..core.config import get_settings
from ..core.db import Database
from ..core.errors import NotFoundError
from ..security.auth import Principal, authenticate, extract_bearer
from .executor import AgentExecutor, recover_stale_runs
from .speech import MAX_BYTES, transcribe
from .llm import LLMProvider, NvidiaLLM

STATIC = pathlib.Path(__file__).resolve().parent.parent / "static"


class VoiceLogIn(BaseModel):
    """Request body for the voice debug log."""
    events: list[dict] = Field(default_factory=list, max_length=80)
    ua: str = ""


_VOICE_LOG: dict[int, list] = {}          # in-memory only (last ~200 status lines per user); never persisted


log = logging.getLogger(__name__)
_BG: set = set()          # strong refs so background runs are not garbage-collected


class ChatIn(BaseModel):
    """Request body for a chat message; background=true returns 202 immediately and the client polls the run."""
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None
    background: bool = False           # return at once (202) and let the client poll /agent/runs/{id}: slow bookings outlast the API gateway's 30 s limit
    run_id: str | None = None          # optional client-chosen id so a UI can poll /agent/runs/{id} live


def build_agent_router(db: Database, llm: LLMProvider) -> APIRouter:
    """Routes for the agent: chat, runs, sessions, transcription and the voice log."""
    executor = AgentExecutor(db, llm)
    r = APIRouter()

    async def creds(authorization: Annotated[str | None, Header()] = None):
        """Dependency that authenticates the caller and checks the agent:use scope."""
        token = extract_bearer(authorization)
        who = await authenticate(db, token)
        who.require("agent:use")
        return who, token
    C = Annotated[tuple[Principal, str], Depends(creds)]

    @r.post("/agent/chat")
    async def chat(body: ChatIn, c: C):
        """Run the agent on a message. Synchronous by default; with background=true the run is saved first and 202 is returned."""
        who, token = c
        rid = None
        if body.run_id:
            try:
                rid = uuid.UUID(body.run_id)
            except ValueError:
                raise NotFoundError("invalid run_id")
        if not body.background:
            return await executor.chat(who, token, body.message, body.conversation_id, rid)
        # Persist the conversation turn and the run row BEFORE acknowledging: an immediate poll always finds the run,
        # and if the process dies mid-run the row is recovered to a terminal status (executor.recover_stale_runs).
        t0 = time.monotonic()
        cid, state, rid = await executor.start_run(who, body.message, body.conversation_id, rid)

        async def work():
            """Background task: execute the run and, if it crashes, mark it interrupted from its recorded steps."""
            try:
                await executor.execute(who, token, body.message, cid, state, rid, t0)
            except Exception:
                log.exception("background agent run %s failed", rid)
                await recover_stale_runs(db, stale_after_s=0, run_id=rid)       # finalize from what was recorded
        t = asyncio.create_task(work())
        _BG.add(t)
        t.add_done_callback(_BG.discard)
        return JSONResponse({"run_id": str(rid), "conversation_id": cid, "status": "running"}, status_code=202)

    @r.post("/agent/transcribe")
    async def transcribe_audio(request: Request, c: C):
        """Body = a 16 kHz mono WAV clip (audio/wav). Returns {"text": "..."} (voice input for the console)."""
        who, _ = c
        from ..core.errors import ValidationError
        if int(request.headers.get("content-length") or 0) > MAX_BYTES:
            raise ValidationError("recording is too long")
        buf = bytearray()
        async for chunk in request.stream():          # cap while streaming: never buffer an oversized body
            buf += chunk
            if len(buf) > MAX_BYTES:
                raise ValidationError("recording is too long")
        wav = bytes(buf)
        return {"text": await transcribe(wav, who.user_id, get_settings(), [who.name.split()[0]] if getattr(who, "name", "") else [])}

    @r.post("/agent/voicelog")
    async def voicelog_post(body: VoiceLogIn, c: C):
        """Store voice-assistant debug events for the caller (bounded in memory)."""
        if c[0].user_id not in _VOICE_LOG and len(_VOICE_LOG) >= 100:
            _VOICE_LOG.pop(next(iter(_VOICE_LOG)))          # bounded: evict the oldest user
        log = _VOICE_LOG.setdefault(c[0].user_id, [])
        log.extend({"t": str(e.get("t", ""))[:20], "m": str(e.get("m", ""))[:200]} for e in body.events[:80])
        if body.ua:
            log.append({"t": "", "m": "UA: " + body.ua[:120]})
        del log[:-200]
        return {"ok": True}

    @r.get("/agent/voicelog")
    async def voicelog_get(c: C):
        """Return the caller's recent voice debug events."""
        return {"events": _VOICE_LOG.get(c[0].user_id, [])[-200:]}

    @r.get("/agent/sessions")
    async def sessions(c: C):
        """List the caller's conversations, newest first."""
        rows = await db.rw.fetch(
            "SELECT c.id, c.created_at, c.updated_at, (SELECT content FROM messages m WHERE m.conversation_id=c.id "
            "ORDER BY id LIMIT 1) AS first_message FROM conversations c WHERE c.user_id=$1 ORDER BY c.updated_at DESC LIMIT 50",
            c[0].user_id)
        return {"sessions": [{"id": str(x["id"]), "first_message": x["first_message"],
                              "created_at": x["created_at"].isoformat(), "updated_at": x["updated_at"].isoformat()} for x in rows]}

    @r.get("/agent/sessions/{cid}")
    async def session(cid: str, c: C):
        """Return one conversation with its messages."""
        who, _ = c
        try:
            u = uuid.UUID(cid)
        except ValueError:
            raise NotFoundError("conversation not found")
        conv = await db.rw.fetchrow("SELECT id, state FROM conversations WHERE id=$1 AND user_id=$2", u, who.user_id)
        if conv is None:
            raise NotFoundError("conversation not found")
        msgs = await db.rw.fetch("SELECT role, content, created_at FROM messages WHERE conversation_id=$1 ORDER BY id", u)
        return {"id": cid, "state": conv["state"], "messages": [
            {"role": m["role"], "content": m["content"], "created_at": m["created_at"].isoformat()} for m in msgs]}

    @r.get("/agent/runs")
    async def runs(c: C, limit: int = 30):
        """List the caller's recent agent runs."""
        rows = await db.rw.fetch(
            "SELECT id, user_message, status, steps_used, latency_ms, model, created_at FROM agent_runs "
            "WHERE user_id=$1 ORDER BY created_at DESC LIMIT $2", c[0].user_id, max(1, min(limit, 100)))
        return {"runs": [{"id": str(x["id"]), "user_message": x["user_message"], "status": x["status"],
                          "steps_used": x["steps_used"], "latency_ms": x["latency_ms"], "model": x["model"],
                          "created_at": x["created_at"].isoformat()} for x in rows]}

    @r.get("/agent/runs/{run_id}")
    async def run(run_id: str, c: C):
        """Return one run with its steps; first finishes it as interrupted if its process died."""
        who, _ = c
        try:
            u = uuid.UUID(run_id)
        except ValueError:
            raise NotFoundError("run not found")
        await recover_stale_runs(db, run_id=u, user_id=who.user_id)     # a silent, dead run becomes terminal when polled
        row = await db.rw.fetchrow("SELECT * FROM agent_runs WHERE id=$1 AND user_id=$2", u, who.user_id)
        if row is None:
            raise NotFoundError("run not found")
        steps = await db.rw.fetch("SELECT step_no, kind, tool_name, arguments, result, summary, is_error, duration_ms, created_at "
                                  "FROM agent_steps WHERE run_id=$1 ORDER BY id", u)
        return {"run": {**{k: (str(v) if isinstance(v, uuid.UUID) else v.isoformat() if hasattr(v, "isoformat") else v)
                           for k, v in dict(row).items()}},
                "steps": [{**dict(s), "created_at": s["created_at"].isoformat()} for s in steps]}

    return r


def create_agent_app(db: Database | None = None, llm: LLMProvider | None = None, manage_db: bool = True) -> FastAPI:
    """Stand-alone agent service (used by the agent container in Docker Compose)."""
    db = db or Database()
    llm = llm or NvidiaLLM(get_settings())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Open the database, recover runs left over from a crash, close on shutdown."""
        if manage_db:
            await db.start()
        await recover_stale_runs(db)
        yield
        if manage_db:
            await db.stop()

    app = FastAPI(title="MeetOps AI - Agent runtime", version="1.0.0", lifespan=lifespan)
    install_handlers(app)
    app.include_router(build_agent_router(db, llm))

    @app.get("/health")
    async def health():
        """Liveness probe."""
        return {"status": "ok", "model": llm.model}

    @app.get("/ready")
    async def ready():
        """Readiness probe: 200 only when the database answers."""
        ok = await db.healthy()
        return JSONResponse({"status": "ready" if ok else "not_ready"}, status_code=200 if ok else 503)

    @app.get("/")
    async def index():
        """Serve the web console."""
        return FileResponse(STATIC / "index.html")

    return app
