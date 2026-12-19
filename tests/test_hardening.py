"""Public-deployment hardening: origin secret (gateway only), demo account switch and daily cap."""
import httpx

from backend.agent.llm import MockLLM, say
from backend.main import create_combined_app

DEMO = {"Authorization": "Bearer demo-alice-token"}


def client(app, peer="203.0.113.9"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 5000)), base_url="http://t")


async def test_origin_secret_blocks_direct_access(db, monkeypatch):
    monkeypatch.setenv("ORIGIN_SECRET", "s3cret")
    app = create_combined_app(db=db, llm=MockLLM([]))
    async with client(app) as c:
        assert (await c.get("/appointments", headers=DEMO)).status_code == 403          # skipped the gateway
        assert (await c.get("/appointments", headers={**DEMO, "x-origin-secret": "wrong"})).status_code == 403
        assert (await c.get("/appointments", headers={**DEMO, "x-origin-secret": "s3cret"})).status_code == 200
        assert (await c.get("/ready")).status_code == 200                                # health checks stay open
        assert (await c.get("/health")).status_code == 200


async def test_origin_secret_allows_loopback_for_the_agents_own_mcp_calls(db, monkeypatch):
    monkeypatch.setenv("ORIGIN_SECRET", "s3cret")
    app = create_combined_app(db=db, llm=MockLLM([]))
    async with client(app, peer="127.0.0.1") as c:
        assert (await c.get("/appointments", headers=DEMO)).status_code == 200


async def test_secret_unset_means_open_for_local_and_compose(db, monkeypatch):
    monkeypatch.delenv("ORIGIN_SECRET", raising=False)
    app = create_combined_app(db=db, llm=MockLLM([]))
    async with client(app) as c:
        assert (await c.get("/appointments", headers=DEMO)).status_code == 200


async def test_demo_accounts_can_be_switched_off(db, monkeypatch):
    monkeypatch.setenv("DEMO_ENABLED", "false")
    app = create_combined_app(db=db, llm=MockLLM([]))
    async with client(app) as c:
        r = await c.get("/appointments", headers=DEMO)
        assert r.status_code == 403 and r.json()["error"] == "demo_disabled"
        assert (await c.get("/ready")).status_code == 200


async def test_demo_daily_ai_cap(db, mcp_server, monkeypatch):
    monkeypatch.setenv("DEMO_DAILY_AGENT_CALLS", "2")
    app = create_combined_app(db=db, llm=MockLLM([say("ok")] * 5))
    async with client(app) as c:
        codes = [(await c.post("/agent/chat", json={"message": "hi"}, headers=DEMO)).status_code for _ in range(3)]
        assert codes[:2] != [429, 429] and codes[2] == 429
        assert (await c.get("/appointments", headers=DEMO)).status_code == 200           # only the costly calls are capped
