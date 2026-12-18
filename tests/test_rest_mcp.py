import json

import httpx
import pytest
from backend.agent.mcp_client import open_mcp

from backend.api.app import create_app
from tests.conftest import at

A = {"Authorization": "Bearer demo-alice-token"}
R = {"Authorization": "Bearer demo-rahul-token"}
S = {"Authorization": "Bearer demo-sam-token"}


@pytest.fixture
async def client(db):
    app = create_app(db, manage_db=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


def body(day=1, hour=10, emails=("rahul@example.com",), title="Sync"):
    s = at(day, hour)
    return {"title": title, "start_at": s.isoformat(), "end_at": at(day, hour, 30).isoformat(), "member_emails": list(emails)}


async def test_rest_auth(client):
    assert (await client.get("/appointments")).status_code == 401
    assert (await client.get("/appointments", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await client.get("/health")).json() == {"status": "ok"}
    assert (await client.get("/ready")).status_code == 200


async def test_rest_full_lifecycle_and_status_codes(client):
    r = await client.post("/appointments", json=body(), headers=A)
    assert r.status_code == 201
    mid = r.json()["id"]
    assert (await client.post("/appointments", json=body(), headers=S)).status_code == 409           # double booking
    assert (await client.post("/appointments", json=body(title=""), headers=A)).status_code == 422   # pydantic
    assert (await client.post("/appointments", json=body(emails=["ghost@x.io"], hour=12), headers=A)).status_code == 404
    assert (await client.get(f"/appointments/{mid}", headers=S)).status_code == 404                  # not a member
    assert (await client.post(f"/appointments/{mid}/cancel", headers=R)).status_code == 403          # not organizer
    p = await client.patch(f"/appointments/{mid}", json={"start_at": at(1, 15).isoformat(), "end_at": at(1, 15, 30).isoformat()}, headers=A)
    assert p.status_code == 200 and p.json()["version"] == 1
    assert (await client.post(f"/appointments/{mid}/members", json={"emails": ["priya@example.com"]}, headers=A)).status_code == 200
    assert (await client.delete(f"/appointments/{mid}/members/priya@example.com", headers=A)).status_code == 200
    assert (await client.post(f"/appointments/{mid}/cancel", json={"reason": "x"}, headers=A)).json()["status"] == "cancelled"
    assert (await client.get("/appointments", headers=A)).json()["count"] == 1
    logs = (await client.get("/audit/logs", headers=A)).json()["logs"]
    assert {"appointment.book", "appointment.cancel"} <= {x["action"] for x in logs}


async def test_rest_idempotency_header(client):
    h = {**A, "Idempotency-Key": "abc"}
    a, b = await client.post("/appointments", json=body(), headers=h), await client.post("/appointments", json=body(), headers=h)
    assert a.json()["id"] == b.json()["id"] and b.json()["idempotent_replay"] is True


async def test_rest_sql_endpoint_blocks_injection(client):
    ok = await client.post("/reports/query", json={"sql": "SELECT count(*) AS n FROM v_appointments"}, headers=A)
    assert ok.status_code == 200
    for sql in ["DROP TABLE meetings", "SELECT 1; DROP TABLE meetings", "SELECT * FROM users"]:
        bad = await client.post("/reports/query", json={"sql": sql}, headers=A)
        assert bad.status_code == 400 and bad.json()["error"] == "guardrail_blocked"


async def test_sql_injection_in_ordinary_arguments_is_inert(client, db):
    payload = "x'); DROP TABLE meetings;--"
    r = await client.post("/appointments", json=body(title=payload), headers=A)
    assert r.status_code == 201 and r.json()["title"] == payload                 # stored as plain text
    assert (await client.get("/members", params={"q": payload}, headers=A)).json()["count"] == 0
    assert (await client.get("/appointments", params={"status": payload}, headers=A)).status_code == 422
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1


# ------------------------------------------------------------------ MCP (real protocol over HTTP)
async def mcp_call(url, token, name, args):
    async with open_mcp(url, token) as s:
        res = await s.call_tool(name, args)
        return res.isError, json.loads(res.content[0].text[res.content[0].text.index("{"):])


async def test_mcp_tool_discovery(mcp_server):
    async with open_mcp(mcp_server, "demo-alice-token") as s:
        tools = {t.name: t for t in (await s.list_tools()).tools}
    assert set(tools) == {"book_appointment", "cancel_appointment", "reschedule_appointment", "add_member", "remove_member",
                          "find_members", "check_availability", "list_appointments", "get_appointment", "query_database_readonly",
                          "add_contact", "list_contacts", "remove_contact", "book_separate_meetings", "import_contacts",
                          "save_group", "list_groups", "remove_group_members", "delete_group"}
    assert "title" in tools["book_appointment"].inputSchema["properties"]     # schema derived from type hints
    assert all(t.description for t in tools.values())


async def test_mcp_requires_token(mcp_server):
    async with httpx.AsyncClient() as c:
        assert (await c.post(mcp_server, json={}, headers={"Accept": "application/json, text/event-stream"})).status_code == 401
        bad = await c.post(mcp_server, json={}, headers={"Authorization": "Bearer wrong"})
        assert bad.status_code == 401


async def test_mcp_and_rest_produce_identical_results_and_errors(mcp_server, client, db):
    """Same scenario through both interfaces => same DB state and same error semantics."""
    s = at(1, 10)
    args = {"title": "Parity", "start_at": s.isoformat(), "end_at": at(1, 10, 30).isoformat(), "member_emails": ["rahul@example.com"]}
    err, via_mcp = await mcp_call(mcp_server, "demo-alice-token", "book_appointment", args)
    assert not err
    # second booking of same slot through BOTH interfaces gives the same conflict
    err2, mcp_conflict = await mcp_call(mcp_server, "demo-sam-token", "book_appointment", {**args, "title": "Clash"})
    rest_conflict = await client.post("/appointments", json={**args, "title": "Clash"}, headers=S)
    assert err2 and mcp_conflict["error"] == "conflict" and rest_conflict.status_code == 409
    assert mcp_conflict["details"]["busy"] == rest_conflict.json()["details"]["busy"]
    # reschedule via REST what MCP created
    p = await client.patch(f"/appointments/{via_mcp['id']}", json={"start_at": at(1, 15).isoformat(), "end_at": at(1, 15, 30).isoformat()}, headers=A)
    assert p.status_code == 200
    err3, got = await mcp_call(mcp_server, "demo-alice-token", "get_appointment", {"appointment_id": via_mcp["id"]})
    assert got["start_at"] == p.json()["start_at"] and got["version"] == 1
    # permission semantics are identical
    err4, denied = await mcp_call(mcp_server, "demo-rahul-token", "cancel_appointment", {"appointment_id": via_mcp["id"]})
    assert err4 and denied["error"] == "permission_denied"
    assert await db.rw.fetchval("SELECT count(*) FROM meetings") == 1


async def test_mcp_identity_is_per_request_not_shared(mcp_server):
    s = at(1, 10)
    await mcp_call(mcp_server, "demo-alice-token", "book_appointment",
                   {"title": "Mine", "start_at": s.isoformat(), "end_at": at(1, 10, 30).isoformat()})
    _, a = await mcp_call(mcp_server, "demo-alice-token", "list_appointments", {})
    _, sm = await mcp_call(mcp_server, "demo-sam-token", "list_appointments", {})
    assert a["count"] == 1 and sm["count"] == 0


async def test_mcp_readonly_tool_blocks_and_works(mcp_server):
    err, out = await mcp_call(mcp_server, "demo-alice-token", "query_database_readonly", {"sql": "SELECT count(*) AS n FROM v_appointments"})
    assert not err and out["rows"][0]["n"] == 0
    err, out = await mcp_call(mcp_server, "demo-alice-token", "query_database_readonly", {"sql": "DROP TABLE meetings"})
    assert err and out["error"] == "guardrail_blocked"
