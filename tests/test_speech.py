import json

import httpx
import pytest

from backend.agent import speech
from backend.core.config import Settings
from backend.core.errors import ValidationError

WAV = b"RIFF" + b"\x00" * 2000


def cfg():
    s = Settings()
    object.__setattr__(s, "nvidia_api_key", "k")
    return s


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_transcribe_sends_audio_and_returns_clean_text():
    seen = {}

    def h(req):
        seen["body"] = json.loads(req.content)
        seen["auth"] = req.headers["authorization"]
        return httpx.Response(200, json={"choices": [{"message": {"content": ' "Hi Cheri, book Rahul at 4 pm." '}}]})

    text = await speech.transcribe(WAV, 9001, cfg(), ["Rahul", "Priya"], client(h))
    assert text == "Hi Cheri, book Rahul at 4 pm."
    parts = seen["body"]["messages"][0]["content"]
    assert parts[1]["type"] == "input_audio" and parts[1]["input_audio"]["format"] == "wav"
    assert "Rahul" in parts[0]["text"] and "Cheery" in parts[0]["text"] and seen["auth"] == "Bearer k"


async def test_rejects_non_wav_and_oversized():
    with pytest.raises(ValidationError):
        await speech.transcribe(b"not audio" * 300, 9002, cfg(), None, client(lambda r: httpx.Response(200)))
    with pytest.raises(ValidationError):
        await speech.transcribe(b"RIFF" + b"\x00" * (speech.MAX_BYTES + 1), 9002, cfg(), None, client(lambda r: httpx.Response(200)))


async def test_upstream_failure_is_a_clean_error():
    with pytest.raises(speech.SpeechUnavailable):
        await speech.transcribe(WAV, 9003, cfg(), None, client(lambda r: httpx.Response(500)))


async def test_rate_limit_per_user():
    ok = lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})   # noqa: E731
    for _ in range(speech.RATE_PER_MIN):
        await speech.transcribe(WAV, 9004, cfg(), None, client(ok))
    with pytest.raises(speech.RateLimited):
        await speech.transcribe(WAV, 9004, cfg(), None, client(ok))
    await speech.transcribe(WAV, 9005, cfg(), None, client(ok))           # another user is unaffected
