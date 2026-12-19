"""Failure messages must be accurate, and background runs must always reach a terminal status."""
import asyncio
import contextlib
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI

from backend.agent import executor as ex_mod
from backend.agent.app import build_agent_router
from backend.agent.executor import AgentExecutor, outcomes_from_steps, recover_stale_runs
from backend.agent.llm import LLMUnavailable, MockLLM, call, say, use
from backend.api.app import build_router, install_handlers
from backend.core.config import get_settings
from tests.conftest import at

TOK = "demo-alice-token"
S, E = at(2, 10).strftime("%Y-%m-%dT%H:%M:%S"), at(2, 10, 30).strftime("%Y-%m-%dT%H:%M:%S")
BOOK = call("book_appointment", title="Planning", start_at=S, end_at=E)
A = {"Authorization": f"Bearer {TOK}"}


class FlakySession:
    """Wraps a real MCP session; call_tool for chosen tools really runs, then the 'connection' fails or hangs."""
    def __init__(self, inner, tool, mode):
        self.inner, self.tool, self.mode = inner, tool, mode

    async def list_tools(self):
        return await self.inner.list_tools()

    async def call_tool(self, name, args):
        res = await self.inner.call_tool(name, args)
        if name == self.tool:
            if self.mode == "drop":
                raise ConnectionError("connection reset before the response arrived")
            await asyncio.sleep(30)          # response never arrives within the deadline
        return res


def flaky(monkeypatch, tool, mode):
    real = ex_mod.open_mcp

    @contextlib.asynccontextmanager
    async def wrapped(url, token):
        async with real(url, token) as session:
            yield FlakySession(session, tool, mode)
    monkeypatch.setattr(ex_mod, "open_mcp", wrapped)


# ---------------------------------------------------------------- 1. accurate failure messages
async def test_booking_confirmed_then_model_fails_reports_the_booking_id(db, mcp_server, alice):
    out = await AgentExecutor(db, MockLLM([use(BOOK), LLMUnavailable("503 after retries")]), mcp_url=mcp_server).chat(alice, TOK, "book planning")
    mid = await db.rw.fetchval("SELECT id FROM meetings WHERE title='Planning'")
    assert out["status"] == "failed"
    assert f"#{mid}" in out["answer"] and "confirmed" in out["answer"]
    assert "Nothing was changed" not in out["answer"]


async def test_failure_before_any_change_still_says_nothing_changed(db, mcp_server, alice):
    out = await AgentExecutor(db, MockLLM([LLMUnavailable("down")]), mcp_url=mcp_server).chat(alice, TOK, "book planning")
    assert "Nothing was changed" in out["answer"] and "language model" in out["answer"]


async def test_lost_connection_after_a_write_reports_unknown_outcome(db, mcp_server, alice, monkeypatch):
    flaky(monkeypatch, "book_appointment", "drop")
    out = await AgentExecutor(db, MockLLM([use(BOOK), say("Booked!")]), mcp_url=mcp_server).chat(alice, TOK, "book planning")
    assert out["status"] == "failed"
    assert "unknown" in out["answer"] and "book appointment" in out["answer"]
    assert "Nothing was changed" not in out["answer"] and "Booked!" not in out["answer"]     # the model is not allowed to claim success
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1                        # the call really had gone through


async def test_deadline_during_a_write_reports_unknown_outcome(db, mcp_server, alice, monkeypatch):
    flaky(monkeypatch, "book_appointment", "hang")
    ex = AgentExecutor(db, MockLLM([use(BOOK), say("ok")]), settings=replace(get_settings(), agent_deadline_s=2), mcp_url=mcp_server)
    out = await ex.chat(alice, TOK, "book planning")
    assert out["status"] == "timeout" and "unknown" in out["answer"] and "Nothing was changed" not in out["answer"]


async def test_a_tool_that_returned_an_error_changed_nothing(db, mcp_server, alice):
    bad = call("book_appointment", title="Past", start_at="2020-01-01T10:00:00", end_at="2020-01-01T10:30:00")
    out = await AgentExecutor(db, MockLLM([use(bad), LLMUnavailable("x")]), mcp_url=mcp_server).chat(alice, TOK, "book")
    assert "Nothing was changed" in out["answer"] and "unknown" not in out["answer"]


def test_outcomes_pair_calls_with_results_in_order():
    steps = [{"kind": "tool_call", "tool_name": "book_appointment", "result": None, "is_error": False},
             {"kind": "tool_result", "tool_name": "book_appointment", "is_error": False,
              "result": {"id": 7, "title": "A", "members": [], "start_local": "x"}},
             {"kind": "tool_call", "tool_name": "cancel_appointment", "result": None, "is_error": False}]      # no result recorded
    confirmed, unknown = outcomes_from_steps(steps)
    assert confirmed == ['booked #7 "A" (x)'] and unknown == ["cancel_appointment"]


# ---------------------------------------------------------------- 2. recoverable background runs
@pytest.fixture
async def web(db, mcp_server):
    gate = asyncio.Event()

    async def hold(_msgs):
        await gate.wait()
        return say("done")

    app = FastAPI()
    install_handlers(app)
    app.include_router(build_router(db))
    app.include_router(build_agent_router(db, MockLLM([use(BOOK), hold])))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        c.gate = gate
        yield c


async def poll(web, rid, want, tries=100):
    for _ in range(tries):
        r = await web.get(f"/agent/runs/{rid}", headers=A)
        if r.status_code == 200 and want(r.json()["run"]["status"]):
            return r.json()
        await asyncio.sleep(0.1)
    raise AssertionError("run never reached the expected status")


async def test_polling_immediately_after_202_finds_the_run(web, db):
    r = await web.post("/agent/chat", json={"message": "plan", "background": True}, headers=A)
    assert r.status_code == 202
    rid = r.json()["run_id"]
    first = await web.get(f"/agent/runs/{rid}", headers=A)             # no waiting: the row must already exist
    assert first.status_code == 200 and first.json()["run"]["status"] == "running"
    web.gate.set()
    done = await poll(web, rid, lambda s: s != "running")
    assert done["run"]["status"] == "completed" and done["run"]["final_answer"] == "done"


async def test_interrupted_run_reaches_a_terminal_status_without_replaying_the_booking(web, db):
    r = await web.post("/agent/chat", json={"message": "plan", "background": True}, headers=A)
    rid = r.json()["run_id"]
    for _ in range(100):                                              # wait until the booking really happened
        if await db.rw.fetchval("SELECT count(*) FROM meetings") == 1:
            break
        await asyncio.sleep(0.1)
    for t in [t for t in asyncio.all_tasks() if "work" in repr(t.get_coro())]:
        t.cancel()                                                    # the process 'dies' mid-run (no clean-up code runs)
    await asyncio.sleep(0.3)
    assert (await db.rw.fetchval("SELECT status FROM agent_runs WHERE id=$1::uuid", rid)) == "running"
    await db.rw.execute("UPDATE agent_runs SET heartbeat_at = now() - interval '10 minutes' WHERE id=$1::uuid", rid)

    got = await web.get(f"/agent/runs/{rid}", headers=A)              # polling alone must make it terminal
    run = got.json()["run"]
    mid = await db.rw.fetchval("SELECT id FROM meetings")
    assert run["status"] == "interrupted"
    assert f"#{mid}" in run["final_answer"] and "Nothing was changed" not in run["final_answer"]
    assert any(s["kind"] == "tool_result" and s["tool_name"] == "book_appointment" for s in got.json()["steps"])   # results preserved
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1                                             # nothing replayed
    assert await db.rw.fetchval("SELECT count(*) FROM messages WHERE role='assistant' AND content=$1", run["final_answer"]) == 1


async def test_startup_sweep_finishes_stale_runs_but_leaves_live_ones(db, alice):
    ex = AgentExecutor(db, MockLLM([say("x")]))
    _, _, stale = await ex.start_run(alice, "old", None, None)
    _, _, live = await ex.start_run(alice, "new", None, None)
    await db.rw.execute("UPDATE agent_runs SET heartbeat_at = now() - interval '10 minutes' WHERE id=$1", stale)
    assert await recover_stale_runs(db) == 1
    assert await db.rw.fetchval("SELECT status FROM agent_runs WHERE id=$1", stale) == "interrupted"
    assert await db.rw.fetchval("SELECT status FROM agent_runs WHERE id=$1", live) == "running"
    assert await recover_stale_runs(db) == 0                                                            # idempotent
