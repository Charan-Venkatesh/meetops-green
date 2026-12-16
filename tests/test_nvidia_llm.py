"""NvidiaLLM against a mocked HTTP transport: tool-call parsing, retry/backoff, failure modes."""
import json

import httpx
import pytest

from backend.agent.llm import LLMUnavailable, NvidiaLLM
from backend.core.config import Settings


def llm_with(handler, key="nvapi-test", retries=2):
    s = Settings()
    object.__setattr__(s, "nvidia_api_key", key)
    return NvidiaLLM(s, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), retries=retries)


TOOLS = [{"type": "function", "function": {"name": "find_members", "description": "d", "parameters": {"type": "object"}}}]


async def test_parses_tool_calls_and_sends_tools(monkeypatch):
    seen = {}

    def handler(req: httpx.Request):
        seen["body"], seen["auth"] = json.loads(req.content), req.headers["authorization"]
        return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "find_members", "arguments": '{"query": "rahul"}'}}]}}],
            "usage": {"total_tokens": 42}})
    r = await llm_with(handler).chat([{"role": "user", "content": "hi"}], TOOLS)
    assert r.tool_calls[0].name == "find_members" and r.tool_calls[0].arguments == {"query": "rahul"}
    assert seen["body"]["tools"] == TOOLS and seen["body"]["tool_choice"] == "auto" and seen["auth"] == "Bearer nvapi-test"
    assert r.usage["total_tokens"] == 42


async def test_malformed_tool_arguments_are_flagged_not_crashed():
    def handler(req):
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
            {"id": "c1", "function": {"name": "x", "arguments": "{oops"}}]}}]})
    r = await llm_with(handler).chat([], TOOLS)
    assert r.tool_calls[0].arguments is None


async def test_retries_transient_errors_then_succeeds(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", lambda *_: _noop())
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return httpx.Response(503) if n["c"] < 3 else httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    assert (await llm_with(handler, retries=3).chat([], [])).content == "ok" and n["c"] == 3


async def test_gives_up_with_clean_error_after_retries(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", lambda *_: _noop())
    with pytest.raises(LLMUnavailable):
        await llm_with(lambda req: httpx.Response(429), retries=2).chat([], [])


async def test_network_failure_and_auth_failure_and_missing_key(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", lambda *_: _noop())

    def boom(req):
        raise httpx.ConnectError("down")
    with pytest.raises(LLMUnavailable):
        await llm_with(boom, retries=1).chat([], [])
    with pytest.raises(LLMUnavailable, match="401"):
        await llm_with(lambda req: httpx.Response(401)).chat([], [])          # no pointless retries on 4xx
    with pytest.raises(LLMUnavailable, match="NVIDIA_API_KEY"):
        await llm_with(lambda req: httpx.Response(200), key="").chat([], [])


async def _noop():
    return None
