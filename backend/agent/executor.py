"""Agent runtime: natural language -> dynamic MCP tool discovery -> tool execution -> synthesized answer.

Guarantees: bounded steps, hard deadline, tool errors fed back for self-correction, every step persisted
(agent_steps), the user's own token forwarded to MCP (no privilege escalation), idempotent bookings."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid

from ..core.config import Settings, get_settings
from ..core.db import Database
from ..security.auth import Principal
from ..services.common import jsonable, redact
from .llm import LLMProvider, LLMUnavailable
from .mcp_client import open_mcp
from .memory import Memory
from .prompts import system_prompt

log = logging.getLogger("meetops.agent")
MAX_RESULT_CHARS = 6000


def to_openai_tools(mcp_tools) -> list[dict]:
    return [{"type": "function", "function": {"name": t.name, "description": t.description or "",
                                              "parameters": t.inputSchema or {"type": "object", "properties": {}}}}
            for t in mcp_tools]


class AgentExecutor:
    def __init__(self, db: Database, llm: LLMProvider, settings: Settings | None = None, mcp_url: str | None = None):
        self.db, self.llm = db, llm
        self.s = settings or get_settings()
        self.mcp_url = mcp_url or self.s.mcp_url
        self.memory = Memory(db)

    # -------------------------------------------------------------- persistence helpers
    async def _step(self, run_id, n, kind, *, tool=None, args=None, result=None, summary=None, is_error=False, ms=None):
        await self.db.rw.execute(
            "INSERT INTO agent_steps(run_id, step_no, kind, tool_name, arguments, result, summary, is_error, duration_ms) "
            "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)", run_id, n, kind, tool,
            redact(jsonable(args)) if args is not None else None,
            jsonable(result) if result is not None else None, summary, is_error, ms)

    @staticmethod
    def _update_state(state: dict, tool: str, payload) -> dict:
        if not isinstance(payload, dict):
            return state
        if payload.get("id") and "members" in payload and "title" in payload:       # an appointment
            state["last_meeting"] = {"id": payload["id"], "title": payload["title"],
                                     "start_local": payload.get("start_local"), "status": payload.get("status")}
        if tool == "find_members" and isinstance(payload.get("members"), list):
            people = state.setdefault("people", {})
            for m in payload["members"]:
                people[m["name"]] = m["email"]
            while len(people) > 20:
                people.pop(next(iter(people)))
        return state

    # -------------------------------------------------------------- main entry
    async def chat(self, who: Principal, token: str, message: str, conversation_id: str | None = None,
                   run_id: uuid.UUID | None = None) -> dict:
        t0 = time.monotonic()
        cid, state = await self.memory.open(who.user_id, conversation_id)
        await self.memory.add_message(cid, "user", message)
        run_id = run_id or uuid.uuid4()
        await self.db.rw.execute(
            "INSERT INTO agent_runs(id, conversation_id, user_id, user_message, model) VALUES($1,$2,$3,$4,$5)",
            run_id, uuid.UUID(cid), who.user_id, message, self.llm.model)

        status, answer, steps_used, tools_called = "failed", "", 0, []
        step_no = 0
        try:
            async with open_mcp(self.mcp_url, token) as session:
                tools = to_openai_tools((await session.list_tools()).tools)        # dynamic discovery
                step_no += 1
                await self._step(run_id, step_no, "decision",
                                 summary=f"Discovered {len(tools)} MCP tools: {', '.join(t['function']['name'] for t in tools)}")
                history = await self.memory.history(cid, self.s.agent_history_messages)
                messages = [{"role": "system", "content": system_prompt(who, state)}, *history]
                try:
                    async with asyncio.timeout(self.s.agent_deadline_s):
                        for steps_used in range(1, self.s.agent_max_steps + 1):
                            resp = await self.llm.chat(messages, tools)
                            if not resp.tool_calls:
                                answer, status = (resp.content or "").strip(), "completed"
                                step_no += 1
                                await self._step(run_id, step_no, "final", summary="Model produced the final answer")
                                break
                            names = [c.name for c in resp.tool_calls]
                            step_no += 1
                            await self._step(run_id, step_no, "decision",
                                             summary=f"Selected tool(s): {', '.join(names)}"
                                                     + (f" | note: {resp.content[:200]}" if resp.content else ""))
                            messages.append({"role": "assistant", "content": resp.content or "", "tool_calls": [
                                {"id": c.id, "type": "function",
                                 "function": {"name": c.name, "arguments": c.raw_arguments or "{}"}}
                                for c in resp.tool_calls]})
                            for c in resp.tool_calls:
                                step_no = await self._run_tool(session, run_id, step_no, c, tools, state, messages)
                                tools_called.append(c.name)
                        else:
                            status = "max_steps"
                            answer = "I couldn't finish within the step limit. Here is what was done so far; please check or rephrase."
                except TimeoutError:
                    status, answer = "timeout", "That took too long and was stopped safely. Please try again."
                    step_no += 1
                    await self._step(run_id, step_no, "error", summary="deadline exceeded", is_error=True)
                except LLMUnavailable as e:   # handled INSIDE the MCP scope: anyio would wrap it in an ExceptionGroup
                    status, answer = "failed", "I'm having trouble reaching the language model right now. Nothing was changed; please try again shortly."
                    step_no += 1
                    await self._step(run_id, step_no, "error", summary=f"LLM unavailable: {e}", is_error=True)
        except LLMUnavailable as e:
            status, answer = "failed", "I'm having trouble reaching the language model right now. Nothing was changed; please try again shortly."
            step_no += 1
            await self._step(run_id, step_no, "error", summary=f"LLM unavailable: {e}", is_error=True)
        except Exception as e:                       # MCP down, etc.
            log.exception("agent run failed")
            status, answer = "failed", "The scheduling tool server is unavailable right now. Nothing was changed; please try again."
            step_no += 1
            await self._step(run_id, step_no, "error", summary=f"{type(e).__name__}: {str(e)[:200]}", is_error=True)

        if not answer:
            answer = "I wasn't able to produce an answer."
        await self.memory.add_message(cid, "assistant", answer)
        await self.memory.save_state(cid, state)
        latency = int((time.monotonic() - t0) * 1000)
        await self.db.rw.execute(
            "UPDATE agent_runs SET final_answer=$2, status=$3, steps_used=$4, latency_ms=$5 WHERE id=$1",
            run_id, answer, status, steps_used, latency)
        return {"conversation_id": cid, "run_id": str(run_id), "answer": answer, "status": status,
                "tools_called": tools_called, "latency_ms": latency}

    # -------------------------------------------------------------- one tool call
    async def _run_tool(self, session, run_id, step_no, c, tools, state, messages) -> int:
        known = {t["function"]["name"] for t in tools}
        step_no += 1

        def feed(payload: str):
            messages.append({"role": "tool", "tool_call_id": c.id,
                             "content": f'<tool_result name="{c.name}" untrusted="true">{payload[:MAX_RESULT_CHARS]}</tool_result>'})

        if c.name not in known:
            msg = f"unknown tool '{c.name}'. Available: {sorted(known)}"
            await self._step(run_id, step_no, "error", tool=c.name, summary=msg, is_error=True)
            feed(json.dumps({"error": "unknown_tool", "message": msg}))
            return step_no
        if c.arguments is None:
            msg = "tool arguments were not valid JSON"
            await self._step(run_id, step_no, "error", tool=c.name, args={"raw": c.raw_arguments[:300]}, summary=msg, is_error=True)
            feed(json.dumps({"error": "invalid_arguments", "message": msg}))
            return step_no

        args = dict(c.arguments)
        if c.name == "book_appointment" and not args.get("idempotency_key"):
            # an LLM retry loop can never create duplicate meetings
            sig = json.dumps([args.get("title"), args.get("start_at"), args.get("end_at"),
                              sorted(args.get("member_emails") or [])], sort_keys=True)
            args["idempotency_key"] = f"agent-{run_id}-{hashlib.sha256(sig.encode()).hexdigest()[:16]}"

        await self._step(run_id, step_no, "tool_call", tool=c.name, args=args, summary=f"Calling {c.name}")
        t0 = time.monotonic()
        try:
            res = await session.call_tool(c.name, args)
            text = res.content[0].text if res.content else ""
            is_error = bool(res.isError)
        except Exception as e:
            text, is_error = json.dumps({"error": "tool_transport_error", "message": str(e)[:200]}), True
        ms = int((time.monotonic() - t0) * 1000)
        try:
            payload = json.loads(text[text.index("{"):]) if "{" in text else text
        except ValueError:
            payload = text
        step_no += 1
        await self._step(run_id, step_no, "tool_result", tool=c.name, result=payload, is_error=is_error, ms=ms,
                         summary=("FAILED: " if is_error else "OK: ") + c.name)
        if not is_error:
            self._update_state(state, c.name, payload)
        feed(text)
        return step_no
