"""Speech-to-text through the NVIDIA API Catalog: a multimodal (audio-capable) chat model transcribes a short WAV clip.
The browser records + converts to 16 kHz mono WAV, so no server-side audio tooling is needed."""
from __future__ import annotations

import base64
import re
import time
from collections import defaultdict, deque

import httpx

from ..core.config import Settings
from ..core.errors import DomainError, ValidationError

MAX_BYTES = 2_000_000                 # ~60 s of 16 kHz mono 16-bit audio
RATE_PER_MIN = 20
_hits: dict[int, deque] = defaultdict(deque)


class SpeechUnavailable(DomainError):
    """Speech-to-text is not configured or the upstream call failed (HTTP 503)."""
    code = "speech_unavailable"
    http_status = 503


class RateLimited(DomainError):
    """Too many transcriptions in a minute (HTTP 429)."""
    code = "rate_limited"
    http_status = 429


def _check_rate(user_id: int) -> None:
    """Sliding one-minute limit per user."""
    now, q = time.time(), _hits[user_id]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE_PER_MIN:
        raise RateLimited("too many voice requests, wait a few seconds")
    q.append(now)


def _clean(text: str) -> str:
    """Strip reasoning tags and quotes from the model's transcript and cap its length."""
    text = re.sub(r"</?think>", "", text or "").strip().strip('"').strip()
    return text[:500]


async def transcribe(wav: bytes, user_id: int, settings: Settings, hint_names: list[str] | None = None,
                     client: httpx.AsyncClient | None = None) -> str:
    """Transcribe a WAV clip with the NVIDIA speech model; contact first names are passed as spelling hints."""
    if not settings.nvidia_api_key:
        raise SpeechUnavailable("NVIDIA_API_KEY is not configured")
    if len(wav) < 1000 or wav[:4] != b"RIFF":
        raise ValidationError("expected a WAV recording")
    if len(wav) > MAX_BYTES:
        raise ValidationError("recording is too long")
    _check_rate(user_id)
    names = ", ".join(sorted(set(["Cheery"] + (hint_names or []))))
    prompt = ("Transcribe this audio exactly as spoken. Output ONLY the transcript, no quotes or commentary. "
              f"The speaker may have an Indian English accent. The assistant is called Cheery. Known names: {names}. "
              "If there is no clear speech, output nothing.")
    payload = {"model": settings.nvidia_stt_model, "temperature": 0, "max_tokens": 400, "messages": [{
        "role": "user", "content": [{"type": "text", "text": prompt},
                                    {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}}]}]}
    own = client is None
    client = client or httpx.AsyncClient(timeout=45)
    try:
        r = await client.post(f"{settings.nvidia_base_url}/chat/completions", json=payload,
                              headers={"Authorization": f"Bearer {settings.nvidia_api_key}"})
    except httpx.HTTPError as e:
        raise SpeechUnavailable(f"speech service unreachable: {type(e).__name__}")
    finally:
        if own:
            await client.aclose()
    if r.status_code != 200:
        raise SpeechUnavailable(f"speech service returned {r.status_code}")
    try:
        return _clean(r.json()["choices"][0]["message"].get("content") or "")
    except Exception:
        raise SpeechUnavailable("unexpected speech service response")
