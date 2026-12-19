"""Agent runtime HTTP interface: /agent/chat, /agent/sessions, /agent/runs/{id} (+ static console)."""

import asyncio
import logging
import pathlib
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
from .executor import AgentExecutor
from .speech import MAX_BYTES, transcribe
from .llm import LLMProvider, NvidiaLLM

STATIC = pathlib.Path(__file__).resolve().parent.parent / "static"


class VoiceLogIn(BaseModel):
    events: list[dict] = Field(default_factory=list, max_length=80)
    ua: str = ""


_VOICE_LOG: dict[int, list] = {}          # in-memory only (last ~200 status lines per user); never persisted


log = logging.getLogger(__name__)
_BG: set = set()          # strong refs so background runs are not garbage-collected


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None
    background: bool = False           # return at once (202) and let the client poll /agent/runs/{id}: slow bookings outlast the API gateway's 30 s limit
    run_id: str | None = None          # optional client-chosen id so a UI can poll /agent/runs/{id} live


def build_agent_router(db: Database, llm: LLMProvider) -> APIRouter:
    executor = AgentExecutor(db, llm)
    r = APIRouter()

    async def creds(authorization: Annotated[str | None, Header()] = None):
        token = extract_bearer(authorization)
        who = await authenticate(db, token)
        who.require("agent:use")
        return who, token
    C = Annotated[tuple[Principal, str], Depends(creds)]

    @r.post("/agent/chat")
    async def chat(body: ChatIn, c: C):
        who, token = c
        rid = None
        if body.run_id:
            try:
                rid = uuid.UUID(body.run_id)
            except ValueError:
                raise NotFoundError("invalid run_id")
        if not body.background:
            return await executor.chat(who, token, body.message, body.conversation_id, rid)
        rid = rid or uuid.uuid4()
        if body.conversation_id:                      # reject a foreign/unknown conversation now, not silently in the background
            try:
                cu = uuid.UUID(body.conversation_id)
            except ValueError:
                raise NotFoundError("conversation not found")
            if await db.rw.fetchval("SELECT 1 FROM conversations WHERE id=$1 AND user_id=$2", cu, who.user_id) is None:
                raise NotFoundError("conversation not found")

        async def work():
            try:
                await executor.chat(who, token, body.message, body.conversation_id, rid)
            except Exception:
                log.exception("background agent run %s failed", rid)
                await db.rw.execute("UPDATE agent_runs SET status='failed', final_answer=$2 WHERE id=$1 AND status='running'",
                                    rid, "Something went wrong before I could finish. Nothing was changed; please try again.")
        t = asyncio.create_task(work())
        _BG.add(t)
        t.add_done_callback(_BG.discard)
        return JSONResponse({"run_id": str(rid), "status": "running"}, status_code=202)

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
        return {"events": _VOICE_LOG.get(c[0].user_id, [])[-200:]}

    @r.get("/agent/sessions")
    async def sessions(c: C):
        rows = await db.rw.fetch(
            "SELECT c.id, c.created_at, c.updated_at, (SELECT content FROM messages m WHERE m.conversation_id=c.id "
            "ORDER BY id LIMIT 1) AS first_message FROM conversations c WHERE c.user_id=$1 ORDER BY c.updated_at DESC LIMIT 50",
            c[0].user_id)
        return {"sessions": [{"id": str(x["id"]), "first_message": x["first_message"],
                              "created_at": x["created_at"].isoformat(), "updated_at": x["updated_at"].isoformat()} for x in rows]}

    @r.get("/agent/sessions/{cid}")
    async def session(cid: str, c: C):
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
        rows = await db.rw.fetch(
            "SELECT id, user_message, status, steps_used, latency_ms, model, created_at FROM agent_runs "
            "WHERE user_id=$1 ORDER BY created_at DESC LIMIT $2", c[0].user_id, max(1, min(limit, 100)))
        return {"runs": [{"id": str(x["id"]), "user_message": x["user_message"], "status": x["status"],
                          "steps_used": x["steps_used"], "latency_ms": x["latency_ms"], "model": x["model"],
                          "created_at": x["created_at"].isoformat()} for x in rows]}

    @r.get("/agent/runs/{run_id}")
    async def run(run_id: str, c: C):
        who, _ = c
        try:
            u = uuid.UUID(run_id)
        except ValueError:
            raise NotFoundError("run not found")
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
    db = db or Database()
    llm = llm or NvidiaLLM(get_settings())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if manage_db:
            await db.start()
        yield
        if manage_db:
            await db.stop()

    app = FastAPI(title="MeetOps AI - Agent runtime", version="1.0.0", lifespan=lifespan)
    install_handlers(app)
    app.include_router(build_agent_router(db, llm))

    @app.get("/health")
    async def health():
        return {"status": "ok", "model": llm.model}

    @app.get("/ready")
    async def ready():
        ok = await db.healthy()
        return JSONResponse({"status": "ready" if ok else "not_ready"}, status_code=200 if ok else 503)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    return app
