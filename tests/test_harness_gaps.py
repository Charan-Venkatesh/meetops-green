"""Harness gates G1.10, G2.5, G3.5, G4.3: DST semantics, request bound, readiness, cross-user run/audit isolation."""
import datetime as dt

import httpx
import pytest
from fastapi import FastAPI

from backend.agent.app import build_agent_router
from backend.agent.llm import MockLLM, say
from backend.api.app import build_router, install_handlers
from backend.services.common import local_iso, to_utc

A = {"Authorization": "Bearer demo-alice-token"}
R = {"Authorization": "Bearer demo-rahul-token"}


def test_dst_spring_forward_and_fall_back_new_york():
    # 2027-03-14 02:00 local does not exist; 10:00 local after the jump is EDT (UTC-4)
    assert to_utc("2027-03-14T10:00:00", "America/New_York") == dt.datetime(2027, 3, 14, 14, 0, tzinfo=dt.timezone.utc)
    assert to_utc("2027-03-13T10:00:00", "America/New_York") == dt.datetime(2027, 3, 13, 15, 0, tzinfo=dt.timezone.utc)
    # fall back 2027-11-07: 10:00 local is EST (UTC-5)
    assert to_utc("2027-11-07T10:00:00", "America/New_York") == dt.datetime(2027, 11, 7, 15, 0, tzinfo=dt.timezone.utc)
    assert local_iso(dt.datetime(2027, 3, 14, 14, 0, tzinfo=dt.timezone.utc), "America/New_York").endswith("-04:00")
    assert local_iso(dt.datetime(2027, 11, 7, 15, 0, tzinfo=dt.timezone.utc), "America/New_York").endswith("-05:00")


def test_offset_aware_input_is_respected_not_reinterpreted():
    assert to_utc("2027-06-01T10:00:00+05:30", "America/New_York") == dt.datetime(2027, 6, 1, 4, 30, tzinfo=dt.timezone.utc)


@pytest.fixture
async def web(db):
    app = FastAPI()
    install_handlers(app)
    app.include_router(build_router(db))
    app.include_router(build_agent_router(db, MockLLM([say("hello"), say("hello again")])))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_agent_request_length_is_bounded(web):
    ok = await web.post("/agent/chat", json={"message": "x" * 2000}, headers=A)
    assert ok.status_code == 200
    too_long = await web.post("/agent/chat", json={"message": "x" * 2001}, headers=A)
    assert too_long.status_code == 422


async def test_runs_and_sessions_are_isolated_between_users(web):
    out = (await web.post("/agent/chat", json={"message": "hi"}, headers=A)).json()
    rid, cid = out["run_id"], out["conversation_id"]
    assert (await web.get(f"/agent/runs/{rid}", headers=A)).status_code == 200
    assert (await web.get(f"/agent/runs/{rid}", headers=R)).status_code == 404            # IDOR on run
    assert cid not in {s["id"] for s in (await web.get("/agent/sessions", headers=R)).json()["sessions"]}
    foreign = await web.post("/agent/chat", json={"message": "hi", "conversation_id": cid}, headers=R)
    assert foreign.status_code == 404                                                      # IDOR on conversation


async def test_audit_log_only_shows_callers_own_events(web, db):
    b = {"title": "Private", "start_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).replace(microsecond=0).isoformat(),
         "end_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2, minutes=30)).replace(microsecond=0).isoformat(),
         "member_emails": []}
    assert (await web.post("/appointments", json=b, headers=A)).status_code == 201
    assert (await web.get("/audit/logs", headers=A)).json()["logs"]
    rahul_actions = {x["action"] for x in (await web.get("/audit/logs", headers=R)).json()["logs"]}
    assert "appointment.book" not in rahul_actions


async def test_ready_reports_database_state(db):
    from backend.main import create_combined_app
    app = create_combined_app(db=db, llm=MockLLM([]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/ready")
    assert r.status_code == 200 and r.json()["status"] == "ready"


async def test_background_chat_returns_at_once_and_finishes(web, db):
    import asyncio
    r = await web.post("/agent/chat", json={"message": "hi", "background": True}, headers=A)
    assert r.status_code == 202
    rid = r.json()["run_id"]
    for _ in range(50):
        got = await web.get(f"/agent/runs/{rid}", headers=A)          # 404 until the run row exists
        if got.status_code == 200 and got.json()["run"]["status"] != "running":
            run = got.json()["run"]
            break
        await asyncio.sleep(0.1)
    assert run["status"] == "completed" and run["final_answer"]
    assert (await web.get(f"/agent/runs/{rid}", headers=R)).status_code == 404
    foreign = await web.post("/agent/chat", json={"message": "x", "background": True, "conversation_id": run["conversation_id"]}, headers=R)
    assert foreign.status_code == 404
