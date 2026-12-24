"""The platform's own reading aloud with OpenAI's models: in a session for those that speak there, else on the endpoint."""

import asyncio
import io
import threading
import time
from collections.abc import Callable, Generator, MutableMapping
from typing import Any

import av
import pytest

from api.db.model_contract import ModelRegistration
from api.db.services import provider_verification
from api.db.services.llm_service import LLMBundle
from api.utils.agent_streaming import sound_response
from common.realtime_speech import SpeechRefused
from core.llm.tts import FuturMixTTS, OpenAITTS
from tests.support.live_transcription import listening_in_a_thread
from tests.support.spoken import SECONDS_PER_CHARACTER, SpeechService

_TEXT = "您好。订单已发货，周二送达！"


def _seconds(sound: bytes) -> float:
    with av.open(io.BytesIO(sound)) as opened:
        return sum(frame.samples for frame in opened.decode(audio=0)) / 24_000


def _wait_for(there: Callable[[], bool]) -> None:
    until = time.monotonic() + 5
    while not there():
        assert time.monotonic() < until
        time.sleep(0.01)


def test_a_text_is_read_in_a_session_as_mp3_with_its_tokens_at_the_end() -> None:
    service = SpeechService()
    with listening_in_a_thread(service) as root:
        *sound, tokens = OpenAITTS("upstream-key", "gpt-realtime-2.1-mini", root).tts(_TEXT)

    assert _seconds(b"".join(piece for piece in sound if isinstance(piece, bytes))) == pytest.approx(SECONDS_PER_CHARACTER * len(_TEXT), abs=0.15)
    assert tokens == 110 + 2 * len(_TEXT)
    assert service.texts == [_TEXT] and service.session["audio"]["output"]["voice"] == "marin"
    assert service.handshakes[0].path == "/v1/realtime?model=gpt-realtime-2.1-mini"


async def test_a_listener_that_leaves_ends_the_session_at_once_and_not_on_the_event_loop() -> None:
    service = SpeechService()
    service.on_ask = "linger"
    closed_on: list[threading.Thread] = []
    left = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        if message.get("body"):
            left.set()
            await asyncio.Event().wait()

    with listening_in_a_thread(service) as root:

        def sound() -> Generator[bytes, None, None]:
            try:
                yield from OpenAITTS("upstream-key", "gpt-realtime-2.1-mini", root).tts(_TEXT)
            finally:
                closed_on.append(threading.current_thread())

        async with asyncio.timeout(10):
            await sound_response(sound())({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
            assert closed_on and closed_on[0] is not threading.main_thread()
            await asyncio.to_thread(_wait_for, service.closed.is_set)


def test_a_text_without_words_is_not_sent() -> None:
    service = SpeechService()
    with listening_in_a_thread(service) as root:
        assert list(OpenAITTS("upstream-key", "gpt-realtime-2.1-mini", root).tts("……")) == []
    assert service.handshakes == []


@pytest.mark.parametrize(
    ("key", "model_name", "manner", "status"),
    [("wrong", "gpt-realtime-2.1", "read", 401), ("upstream-key", "gpt-realtime-9", "read", 404), ("upstream-key", "gpt-realtime-2.1", "limit", 429), ("upstream-key", "gpt-realtime-2.1", "cut", 502)],
)
def test_a_refusal_has_its_status(key: str, model_name: str, manner: str, status: int) -> None:
    service = SpeechService()
    service.on_ask = manner
    with listening_in_a_thread(service) as root, pytest.raises(SpeechRefused) as refused:
        list(OpenAITTS(key, model_name, root).tts(_TEXT))
    assert refused.value.status_code == status


def test_a_model_that_reads_whole_texts_is_not_given_clauses() -> None:
    def parts(driver: Any) -> list[str]:
        bundle = object.__new__(LLMBundle)
        bundle.mdl = driver
        return bundle.speech_parts(_TEXT)

    assert parts(OpenAITTS("key", "gpt-realtime-2.1-mini")) == [_TEXT]
    # On the endpoint, and at a service that sells OpenAI's models on it, nothing has changed.
    clauses = ["您好", "订单已发货", "周二送达"]
    assert parts(OpenAITTS("key", "gpt-4o-mini-tts")) == parts(FuturMixTTS("key", "gpt-realtime-2.1-mini")) == clauses


@pytest.mark.parametrize(
    ("key", "model_name", "manner", "reason"),
    [
        ("upstream-key", "gpt-realtime-2.1-mini", "read", None),
        ("wrong", "gpt-realtime-2.1-mini", "read", "API key"),
        ("upstream-key", "gpt-realtime-9", "read", "model or provider endpoint"),
        ("upstream-key", "gpt-realtime-2.1-mini", "limit", "rate limit"),
    ],
)
async def test_a_speaking_model_is_verified_by_a_word_and_a_failure_names_its_reason(key: str, model_name: str, manner: str, reason: str | None) -> None:
    service = SpeechService()
    service.on_ask = manner
    declaration = ModelRegistration(model_name=model_name, model_types=["tts"], max_tokens=0)
    with listening_in_a_thread(service) as root:
        if reason is None:
            assert await provider_verification.verify_model("OpenAI", key, root, declaration) == {"verified": True, "model_name": model_name, "model_type": "tts"}
            assert service.texts == ["Connection test"]
        else:
            with pytest.raises(ValueError, match=reason) as raised:
                await provider_verification.verify_model("OpenAI", key, root, declaration)
            assert "sk-secret" not in str(raised.value) and "org-secret" not in str(raised.value)
