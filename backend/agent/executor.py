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
# Tools that change data. After a failure the user must be told exactly which of these completed or may have completed.
WRITE_TOOLS = {"book_appointment", "book_separate_meetings", "cancel_appointment", "reschedule_appointment",
               "add_member", "remove_member", "add_contact", "remove_contact", "import_contacts", "save_group",
               "remove_group_members", "delete_group"}
_VERB = {"book_appointment": "booked", "book_separate_meetings": "booked", "cancel_appointment": "cancelled",
         "reschedule_appointment": "rescheduled", "add_member": "changed the attendees of",
         "remove_member": "changed the attendees of"}
STALE_GRACE_S = 15          # a run silent for deadline + grace is considered dead (its process was interrupted)


class _ConnectionLost(Exception):
    """A write tool lost its connection before a result came back: its outcome is unknown."""


def _describe(tool: str, payload) -> list[str]:
    """Human-readable items for one completed write tool call, always including booking ids."""
    verb = _VERB.get(tool)
    if not verb:
        return [f"{tool.replace('_', ' ')} completed"]
    found: list[dict] = []
    if isinstance(payload, dict):
        if payload.get("id") and payload.get("title"):
            found.append(payload)
        for v in payload.values():
            if isinstance(v, list):
                found += [x for x in v if isinstance(x, dict) and x.get("id") and x.get("title")]
    return [f"{verb} #{m['id']} \"{m['title']}\"" + (f" ({m['start_local']})" if m.get("start_local") else "") for m in found] \
        or [f"{tool.replace('_', ' ')} completed"]


def outcomes_from_steps(steps: list) -> tuple[list[str], list[str]]:
    """(confirmed, unknown) write operations of a run, derived ONLY from the persisted steps, in order.
    confirmed = the tool returned success; unknown = the call was sent but no result was recorded, or the
    connection dropped before one came back. A tool that returned an error did not change anything."""
    confirmed: list[str] = []
    unknown: list[str] = []
    pending = None
    for st in steps:
        if st["kind"] == "tool_call" and st["tool_name"] in WRITE_TOOLS:
            pending = st["tool_name"]
        elif st["kind"] == "tool_result" and st["tool_name"] in WRITE_TOOLS:
            payload = st["result"]
            if st["is_error"]:
                if isinstance(payload, dict) and payload.get("error") == "tool_transport_error":
                    unknown.append(st["tool_name"])
            else:
                confirmed += _describe(st["tool_name"], payload)
            pending = None
    if pending:
        unknown.append(pending)
    return confirmed, unknown


def failure_message(base: str, confirmed: list[str], unknown: list[str], retry: str = "please try again shortly") -> str:
    """Accurate failure text: never claims 'nothing was changed' when something was or might have been."""
    parts = [base]
    if confirmed:
        parts.append("These changes were already completed and are confirmed: " + "; ".join(confirmed) + ".")
    if unknown:
        parts.append("The outcome of " + ", ".join(sorted(set(u.replace("_", " ") for u in unknown))) +
                     " is unknown, because the connection was lost before a result came back. "
                     "Check your meetings before trying again.")
    if not confirmed and not unknown:
        parts.append("Nothing was changed; " + retry + ".")
    return " ".join(parts)


def to_openai_tools(mcp_tools) -> list[dict]:
    """Convert MCP tool definitions to the function-calling format the model expects."""
    return [{"type": "function", "function": {"name": t.name, "description": t.description or "",
                                              "parameters": t.inputSchema or {"type": "object", "properties": {}}}}
            for t in mcp_tools]


class AgentExecutor:
    """The agent loop: discovers MCP tools, lets the model call them, and records every step."""
    def __init__(self, db: Database, llm: LLMProvider, settings: Settings | None = None, mcp_url: str | None = None):
        self.db, self.llm = db, llm
        self.s = settings or get_settings()
        self.mcp_url = mcp_url or self.s.mcp_url
        self.memory = Memory(db)

    # -------------------------------------------------------------- persistence helpers
    async def _step(self, run_id, n, kind, *, tool=None, args=None, result=None, summary=None, is_error=False, ms=None):
        """Record one step of a run and refresh the run's heartbeat."""
        await self.db.rw.execute(
            "INSERT INTO agent_steps(run_id, step_no, kind, tool_name, arguments, result, summary, is_error, duration_ms) "
            "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)", run_id, n, kind, tool,
            redact(jsonable(args)) if args is not None else None,
            jsonable(result) if result is not None else None, summary, is_error, ms)
        await self.db.rw.execute("UPDATE agent_runs SET heartbeat_at=now() WHERE id=$1 AND status='running'", run_id)

    @staticmethod
    def _update_state(state: dict, tool: str, payload) -> dict:
        """Remember the last meeting touched so follow-ups like 'move it' resolve."""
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
    async def start_run(self, who: Principal, message: str, conversation_id: str | None = None,
                        run_id: uuid.UUID | None = None) -> tuple[str, dict, uuid.UUID]:
        """Persist the conversation turn and the run row (status 'running'). Called BEFORE a background request is
        acknowledged, so a client that polls immediately always finds the run, and a crash leaves a recoverable row."""
        cid, state = await self.memory.open(who.user_id, conversation_id)
        await self.memory.add_message(cid, "user", message)
        run_id = run_id or uuid.uuid4()
        await self.db.rw.execute(
            "INSERT INTO agent_runs(id, conversation_id, user_id, user_message, model) VALUES($1,$2,$3,$4,$5)",
            run_id, uuid.UUID(cid), who.user_id, message, self.llm.model)
        return cid, state, run_id

    async def chat(self, who: Principal, token: str, message: str, conversation_id: str | None = None,
                   run_id: uuid.UUID | None = None) -> dict:
        """Synchronous convenience: start_run followed by execute."""
        t0 = time.monotonic()
        cid, state, run_id = await self.start_run(who, message, conversation_id, run_id)
        return await self.execute(who, token, message, cid, state, run_id, t0)

    async def _outcomes(self, run_id) -> tuple[list[str], list[str]]:
        """Confirmed and unknown changes of a run, read from its persisted steps."""
        rows = await self.db.rw.fetch("SELECT kind, tool_name, result, is_error FROM agent_steps WHERE run_id=$1 ORDER BY id", run_id)
        return outcomes_from_steps([dict(r) for r in rows])

    async def execute(self, who: Principal, token: str, message: str, cid: str, state: dict, run_id: uuid.UUID,
                      t0: float | None = None) -> dict:
        """Run the loop within the step and time limits; always finishes the run row with an accurate status and answer."""
        t0 = t0 or time.monotonic()
        status, answer, steps_used, tools_called = "failed", "", 0, []
        step_no = 0
        llm_down = "I'm having trouble reaching the language model right now."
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
                except _ConnectionLost:
                    status = "failed"
                    answer = failure_message("The connection to the scheduling tools was lost.", *await self._outcomes(run_id))
                except TimeoutError:
                    status = "timeout"
                    step_no += 1
                    await self._step(run_id, step_no, "error", summary="deadline exceeded", is_error=True)
                    answer = failure_message("That took too long and was stopped.", *await self._outcomes(run_id), retry="please try again")
                except LLMUnavailable as e:   # handled INSIDE the MCP scope: anyio would wrap it in an ExceptionGroup
                    status = "failed"
                    step_no += 1
                    await self._step(run_id, step_no, "error", summary=f"LLM unavailable: {e}", is_error=True)
                    answer = failure_message(llm_down, *await self._outcomes(run_id))
        except LLMUnavailable as e:
            status = "failed"
            step_no += 1
            await self._step(run_id, step_no, "error", summary=f"LLM unavailable: {e}", is_error=True)
            answer = failure_message(llm_down, *await self._outcomes(run_id))
        except Exception as e:                       # MCP down, etc.
            log.exception("agent run failed")
            status = "failed"
            step_no += 1
            await self._step(run_id, step_no, "error", summary=f"{type(e).__name__}: {str(e)[:200]}", is_error=True)
            answer = failure_message("The scheduling tool server became unavailable.", *await self._outcomes(run_id), retry="please try again")

        if not answer:
            answer = "I wasn't able to produce an answer."
        await self.memory.add_message(cid, "assistant", answer)
        await self.memory.save_state(cid, state)
        latency = int((time.monotonic() - t0) * 1000)
        await self.db.rw.execute(
            "UPDATE agent_runs SET final_answer=$2, status=$3, steps_used=$4, latency_ms=$5, heartbeat_at=now() WHERE id=$1",
            run_id, answer, status, steps_used, latency)
        return {"conversation_id": cid, "run_id": str(run_id), "answer": answer, "status": status,
                "tools_called": tools_called, "latency_ms": latency}

    # -------------------------------------------------------------- one tool call
    async def _run_tool(self, session, run_id, step_no, c, tools, state, messages) -> int:
        """Execute one tool call through MCP, record it, and feed the (untrusted) result back to the model."""
        known = {t["function"]["name"] for t in tools}
        step_no += 1

        def feed(payload: str):
            """Append a tool result to the model's messages, wrapped and length-limited as untrusted data."""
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
        lost = False
        try:
            res = await session.call_tool(c.name, args)
            text = res.content[0].text if res.content else ""
            is_error = bool(res.isError)
        except Exception as e:
            text, is_error, lost = json.dumps({"error": "tool_transport_error", "message": str(e)[:200]}), True, True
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
        if lost and c.name in WRITE_TOOLS:      # the call may or may not have run: stop, do not guess or retry
            raise _ConnectionLost(c.name)
        return step_no


# ------------------------------------------------------------------ recovery of interrupted runs
async def recover_stale_runs(db: Database, stale_after_s: int | None = None, run_id: uuid.UUID | None = None,
                             user_id: int | None = None) -> int:
    """Give every 'running' run whose process died a terminal status ('interrupted') and an accurate final answer.

    A run is stale when it has recorded no step for `stale_after_s` (default: agent deadline + grace; a live run
    always records a step well inside that). Recovery NEVER re-executes anything: the answer is built from the
    persisted tool results, so recorded bookings are reported by id and calls with no recorded result are reported
    as 'outcome unknown'. Safe to call concurrently and repeatedly (only rows still 'running' are touched)."""
    limit = stale_after_s if stale_after_s is not None else get_settings().agent_deadline_s + STALE_GRACE_S
    rows = await db.rw.fetch(
        "SELECT id, conversation_id FROM agent_runs WHERE status='running' "
        "AND heartbeat_at < now() - ($1 || ' seconds')::interval AND ($2::uuid IS NULL OR id=$2) "
        "AND ($3::int IS NULL OR user_id=$3)", str(limit), run_id, user_id)
    memory, n = Memory(db), 0
    for r in rows:
        steps = await db.rw.fetch("SELECT kind, tool_name, result, is_error FROM agent_steps WHERE run_id=$1 ORDER BY id", r["id"])
        answer = failure_message("This request was interrupted before it finished (the server restarted or lost its connection).",
                                 *outcomes_from_steps([dict(x) for x in steps]), retry="please send it again")
        done = await db.rw.fetchval(
            "UPDATE agent_runs SET status='interrupted', final_answer=$2, heartbeat_at=now() "
            "WHERE id=$1 AND status='running' RETURNING 1", r["id"], answer)
        if done:
            await memory.add_message(str(r["conversation_id"]), "assistant", answer)
            n += 1
    if n:
        log.warning("recovered %s interrupted agent run(s)", n)
    return n
