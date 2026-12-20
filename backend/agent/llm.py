"""LLM providers behind one interface: NvidiaLLM (OpenAI-compatible API Catalog) and MockLLM (tests/CI)."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

import httpx

from ..core.config import Settings, get_settings

log = logging.getLogger("meetops.llm")


class LLMUnavailable(Exception):
    """The model could not be reached / returned a non-recoverable error."""


@dataclass
class ToolCall:
    """One tool call requested by the model; arguments is None when the model produced invalid JSON."""
    id: str
    name: str
    arguments: dict | None            # None => the model produced unparsable JSON
    raw_arguments: str = ""


@dataclass
class LLMResponse:
    """A model reply: text, requested tool calls and token usage."""
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


class LLMProvider(Protocol):
    """What the agent needs from a model; implemented by NvidiaLLM and MockLLM."""
    model: str
    async def chat(self, messages: list[dict], tools: list[dict]) -> LLMResponse: ...


class NvidiaLLM:
    """NVIDIA API Catalog (https://build.nvidia.com), OpenAI-compatible /chat/completions with tools.
    Retries transient failures (429/5xx/timeouts) with exponential backoff."""

    def __init__(self, settings: Settings | None = None, client: httpx.AsyncClient | None = None, retries: int = 3):
        self.s = settings or get_settings()
        self.model = self.s.nvidia_model
        self.retries = retries
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(45, connect=10))

    async def chat(self, messages: list[dict], tools: list[dict]) -> LLMResponse:
        """Call the chat-completions endpoint, retrying transient failures with backoff; raises LLMUnavailable when it gives up."""
        if not self.s.nvidia_api_key:
            raise LLMUnavailable("NVIDIA_API_KEY is not configured")
        payload = {"model": self.model, "messages": messages, "temperature": 0.1, "max_tokens": 1024}
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                r = await self._client.post(f"{self.s.nvidia_base_url}/chat/completions", json=payload,
                                            headers={"Authorization": f"Bearer {self.s.nvidia_api_key}"})
                if r.status_code in (429, 500, 502, 503, 504):
                    raise httpx.HTTPStatusError(f"transient {r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                return self._parse(r.json())
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code not in (429, 500, 502, 503, 504):
                    raise LLMUnavailable(f"LLM request rejected: HTTP {e.response.status_code}") from e
                last = e
                log.warning("LLM transient failure (attempt %s): %s", attempt + 1, e)
                if attempt < self.retries:
                    await asyncio.sleep(min(2 ** attempt, 8))
        raise LLMUnavailable(f"LLM unavailable after {self.retries + 1} attempts: {type(last).__name__}") from last

    @staticmethod
    def _parse(data: dict) -> LLMResponse:
        """Convert a raw API response to an LLMResponse."""
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as e:
            raise LLMUnavailable("malformed LLM response") from e
        calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function", {})
            raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else dict(raw)
                if not isinstance(args, dict):
                    args = None
            except (json.JSONDecodeError, TypeError, ValueError):
                args = None
            calls.append(ToolCall(tc.get("id") or f"call_{i}", fn.get("name", ""), args, raw if isinstance(raw, str) else json.dumps(raw)))
        return LLMResponse(content=msg.get("content"), tool_calls=calls, usage=data.get("usage") or {})


ScriptItem = LLMResponse | Callable[[list[dict]], LLMResponse | Awaitable[LLMResponse]] | Exception


class MockLLM:
    """Deterministic scripted model: each call to chat() pops the next scripted item.
    Items may be an LLMResponse, an Exception to raise, or a callable(messages) -> LLMResponse."""

    model = "mock-llm"

    def __init__(self, script: list[ScriptItem]):
        self.script = list(script)
        self.calls: list[list[dict]] = []

    async def chat(self, messages: list[dict], tools: list[dict]) -> LLMResponse:
        """Return the next scripted reply (deterministic evaluations and tests)."""
        self.calls.append(messages)
        if not self.script:
            return LLMResponse(content="(mock script exhausted)")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(messages)
            if asyncio.iscoroutine(item):
                item = await item
        return item


def call(name: str, **args) -> ToolCall:
    """Test helper: ToolCall with a stable id."""
    return ToolCall(id=f"call_{name}", name=name, arguments=args, raw_arguments=json.dumps(args))


def say(text: str) -> LLMResponse:
    """Scripted reply with plain text."""
    return LLMResponse(content=text)


def use(*calls: ToolCall, text: str | None = None) -> LLMResponse:
    """Scripted reply that calls tools."""
    return LLMResponse(content=text, tool_calls=list(calls))
