"""An answer read aloud while it is written: off the event loop, by the sentence for a model that speaks in a session, and no longer than somebody listens."""

import asyncio
import base64
import io
import json
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, MutableMapping
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any

import av
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.responses import StreamingResponse
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

import agent.canvas as canvas_module
from agent.canvas import Canvas
from api.db.db_models import Dialog
from api.db.services import dialog_service
from api.db.services.llm_service import LLMBundle
from core.llm.tts import OpenAITTS
from core.utils.answer_speech import SpeechText, clean_tts_text
from core.utils.redis_conn import REDIS_CONN
from tests.support.deferred_message import FIRST, Model, Probe, message_graph
from tests.support.live_transcription import listening_in_a_thread
from tests.support.spoken import SECONDS_PER_CHARACTER, SpeechService, tone

_SENTENCES = [
    "The parcel left the warehouse this morning, and the carrier has confirmed that it is on its way. ",
    "It should reach you on Tuesday before noon, unless the weather in the mountains gets any worse. ",
    "Is there anything else that you would like to know about it",
]
_ANSWER = "".join(_SENTENCES)
_THOUGHT = "The user asks for the parcel, so the tracking page has to be looked at first. Then I answer."
_SPOKEN = [sentence.strip() for sentence in _SENTENCES]
_QUESTION = [{"role": "user", "content": "Where is my parcel?"}]

Answers = Callable[[Any], AsyncIterator[dict[str, Any]]]


def _bundle(driver: Any) -> LLMBundle:
    """The real bundle around a driver, without the database."""
    bundle = object.__new__(LLMBundle)
    bundle.mdl, bundle.db, bundle.langfuse = driver, None, None
    bundle.tenant_id, bundle.model_config = "tenant-unit", {"id": "speech", "llm_factory": "Builtin", "llm_name": "speech"}
    return bundle


class _Clauses:
    """A model on an endpoint of its own. It answers once the event loop has run something else."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.held_up = 0
        self.released = threading.Event()
        self.loop: asyncio.AbstractEventLoop | None = None

    def tts(self, text: str) -> Iterator[bytes | int]:
        self.texts.append(text)
        self.released.clear()
        assert self.loop is not None
        self.loop.call_soon_threadsafe(self.released.set)
        self.held_up += not self.released.wait(2)
        yield text.encode()
        yield 1


class _EndlessService(SpeechService):
    """Speaks on and on, until the caller hangs up."""

    def __init__(self) -> None:
        super().__init__()
        self.hung_up = threading.Event()

    async def _read(self, connection: ServerConnection, response_id: str, text: str, manner: str) -> None:
        try:
            await self._say(connection, "response.created", response={"id": response_id, "status": "in_progress"})
            while True:
                await self._say(connection, "response.output_audio.delta", response_id=response_id, delta=base64.b64encode(tone(0.4)).decode())
                await asyncio.sleep(0.02)
        except ConnectionClosed:
            pass
        finally:
            self.hung_up.set()


class _Counted(OpenAITTS):
    """Knows how many of its readings are not over."""

    running = 0

    def tts(self, text: str, voice: str | None = None) -> Iterator[bytes | int]:
        self.running += 1
        try:
            yield from super().tts(text, voice)
        finally:
            self.running -= 1


class _ChatBundle(LLMBundle):
    def __init__(self) -> None:
        self.db, self.langfuse, self.trace_context, self.max_length = None, None, {}, 1024

    async def async_chat_streamly_delta(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[str]:
        for word in _words():
            yield word

    async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> str:
        return _ANSWER


def _wait_for(there: Callable[[], bool]) -> None:
    until = time.monotonic() + 10
    while not there():
        assert time.monotonic() < until
        time.sleep(0.01)


def _words() -> list[str]:
    """A model's stream: what it thinks, and its answer."""

    def split(text: str) -> list[str]:
        first, *others = text.split(" ")
        return [first, *(f" {word}" for word in others)]

    return ["<think>", *split(_THOUGHT), "</think>", *split(_ANSWER)]


@pytest.fixture(params=["solo", "chat", "canvas"])
def answers(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession) -> Iterator[Answers]:
    """The three streams that read an answer aloud; each yields its events' text and sound under the same names."""
    monkeypatch.setenv("RAGFLOW_TTS_CACHE_TTL_SECONDS", "0")
    dialog = Dialog(
        kb_ids=[],
        llm_id="chat",
        tenant_id="tenant-unit",
        llm_setting={},
        prompt_config={"system": "Answer", "parameters": [], "tts": True},
        top_n=6,
        similarity_threshold=0.2,
        vector_similarity_weight=0.3,
    )
    monkeypatch.setattr(dialog_service, "_resolve_dialog_primary_model_config", lambda *_: {"mdl_type": "chat", "llm_name": "chat", "max_tokens": 8192})
    monkeypatch.setattr(dialog_service.TenantLangfuseService, "filter_by_tenant", classmethod(lambda cls, db, tenant_id: None))
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "get_field_map", classmethod(lambda cls, db, kb_ids: {}))
    monkeypatch.setattr(dialog_service, "message_fit_in", lambda messages, limit: (1, messages))
    canvases: list[Canvas] = []

    def solo(speaker: LLMBundle) -> AsyncIterator[dict[str, Any]]:
        def build(db: Any, tenant_id: str, config: dict[str, Any], **kwargs: Any) -> LLMBundle:
            if config.get("speaks"):
                speaker.db = db
                return speaker
            return _ChatBundle()

        monkeypatch.setattr(dialog_service, "get_tenant_default_model_by_type", lambda *_: {"speaks": True})
        monkeypatch.setattr(dialog_service, "LLMBundle", build)
        return dialog_service.async_chat_solo(Session(), dialog, _QUESTION)

    def chat(speaker: LLMBundle) -> AsyncIterator[dict[str, Any]]:
        def models(db: Any, _dialog: Any) -> tuple[Any, ...]:
            speaker.db = db
            return [], None, None, _ChatBundle(), speaker

        monkeypatch.setattr(dialog_service, "get_models", models)
        return dialog_service.async_chat(dialog, _QUESTION, async_db)

    async def canvas(speaker: LLMBundle) -> AsyncIterator[dict[str, Any]]:
        async def build(*_: Any) -> LLMBundle:
            return speaker

        async def words(self: Model, *args: Any, **kwargs: Any) -> AsyncIterator[str]:
            for word in _words():
                yield word

        monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
        monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
        monkeypatch.setattr(canvas_module, "build_default_bundle_async", build)
        Probe(monkeypatch, "single")
        monkeypatch.setattr(Model, "async_chat_streamly_delta", words)
        graph = message_graph("LLM", "single")
        graph["components"][FIRST]["obj"]["params"].update(content=["{LLM:source@content}"], auto_play=True)
        flow = Canvas(json.dumps(graph), tenant_id="tenant-unit")
        canvases.append(flow)
        async with aclosing(flow.run(query="Where is my parcel?")) as events:
            async for event in events:
                if event["event"] == "message":
                    yield {"answer": event["data"]["content"], "audio_binary": event["data"].get("audio_binary")}

    yield {"solo": solo, "chat": chat, "canvas": canvas}[request.param]
    for flow in canvases:
        flow._thread_pool.shutdown(wait=True)


async def test_the_event_loop_goes_on_while_an_answer_is_read_aloud(answers: Answers) -> None:
    driver = _Clauses()
    driver.loop = asyncio.get_running_loop()
    speaker = _bundle(driver)

    events = [event async for event in answers(speaker)]

    assert len(driver.texts) > len(_SENTENCES) and driver.held_up == 0
    # The worker thread is not given the request's session.
    assert speaker.db is None
    # A model on an endpoint is asked with each piece of the answer, and its sound comes with that piece. The thought is not read.
    assert " ".join(driver.texts) == " ".join(_SPOKEN)
    assert [bytes.fromhex(event["audio_binary"]).decode() for event in events if event["audio_binary"]] == driver.texts


async def test_a_model_that_speaks_in_a_session_is_given_whole_sentences(answers: Answers) -> None:
    service = SpeechService()
    with listening_in_a_thread(service) as root:
        events = [event async for event in answers(_bundle(OpenAITTS("upstream-key", "gpt-realtime-2.1-mini", root)))]

    assert service.texts == _SPOKEN and len(service.handshakes) == len(_SPOKEN)
    sounds = [bytes.fromhex(event["audio_binary"]) for event in events if event["audio_binary"]]
    for sound, sentence in zip(sounds, _SPOKEN, strict=True):
        with av.open(io.BytesIO(sound)) as opened:
            assert sum(frame.samples for frame in opened.decode(audio=0)) / 24_000 == pytest.approx(SECONDS_PER_CHARACTER * len(sentence), abs=0.15)
    # The text is all there, and does not wait for the end of a sentence.
    pieces = [event["answer"] for event in events if not event.get("final")]
    assert "".join(pieces) == _THOUGHT + _ANSWER and len(pieces) > len(_SENTENCES)


async def test_a_listener_that_leaves_ends_the_session(answers: Answers) -> None:
    service = _EndlessService()
    with listening_in_a_thread(service) as root:
        driver = _Counted("upstream-key", "gpt-realtime-2.1-mini", root)

        async def frames() -> AsyncIterator[str]:
            async for event in answers(_bundle(driver)):
                yield json.dumps(event["answer"])

        async def receive() -> dict[str, Any]:
            await asyncio.to_thread(_wait_for, lambda: bool(service.texts))
            return {"type": "http.disconnect"}

        async def send(message: MutableMapping[str, Any]) -> None:
            pass

        async with asyncio.timeout(20):
            await StreamingResponse(frames())({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
            # The synthesis is over with the request, and the service was hung up on.
            assert driver.running == 0
            await asyncio.to_thread(_wait_for, service.hung_up.is_set)
    assert service.texts == _SPOKEN[:1] and len(service.handshakes) == 1


@pytest.fixture
def two_messages(monkeypatch: pytest.MonkeyPatch) -> Iterator[Canvas]:
    """A flow whose first Message plays by itself and whose second does not."""
    monkeypatch.setenv("RAGFLOW_TTS_CACHE_TTL_SECONDS", "0")
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    Probe(monkeypatch, "parallel")
    graph = message_graph("LLM", "parallel")
    graph["components"][FIRST]["obj"]["params"]["auto_play"] = True
    flow = Canvas(json.dumps(graph), tenant_id="tenant-unit")
    yield flow
    flow._thread_pool.shutdown(wait=True)


async def test_only_the_message_that_plays_by_itself_is_read(two_messages: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    driver = _Clauses()
    driver.loop = asyncio.get_running_loop()

    async def build(*_: Any) -> LLMBundle:
        return _bundle(driver)

    monkeypatch.setattr(canvas_module, "build_default_bundle_async", build)
    async with aclosing(two_messages.run(query="hi")) as events:
        ends = [event["data"] async for event in events if event["event"] == "message_end"]

    assert "".join(driver.texts).startswith("A[") and "B[" not in "".join(driver.texts)
    assert [end.get("auto_play") for end in ends] == [True, None]


async def test_a_run_for_text_only_makes_no_sound_and_says_what_plays_by_itself(two_messages: Canvas, monkeypatch: pytest.MonkeyPatch) -> None:
    async def build(*_: Any) -> LLMBundle:
        raise AssertionError("no speech model is needed")

    monkeypatch.setattr(canvas_module, "build_default_bundle_async", build)
    async with aclosing(two_messages.run(query="hi", audio_output="none")) as events:
        seen = [event async for event in events if event["event"] in ("message", "message_end")]

    assert "".join(event["data"].get("content", "") for event in seen).count("[") == 2
    assert not any(event["data"].get("audio_binary") for event in seen)
    assert [event["data"].get("auto_play") for event in seen if event["event"] == "message_end"] == [True, None]


def _speaker(whole: bool) -> Any:
    return SimpleNamespace(mdl=SimpleNamespace(reads_whole_text=whole))


def _read(pieces: list[str], *, whole: bool = True, over: int = 0) -> list[str]:
    speech = SpeechText(_speaker(whole), over=over)
    return [due for piece in pieces if (due := speech.due(piece))] + [rest for rest in [speech.rest()] if rest]


@pytest.mark.parametrize(
    ("pieces", "calls"),
    [
        (["您好。", "订单已发货，预计周二中午之前送达！还有", "别的问题吗？"], ["您好。订单已发货，预计周二中午之前送达！", "还有别的问题吗？"]),
        # The number of a list belongs to what follows it, and a decimal point ends nothing.
        (["请按下面的步骤来操作这台机器：\n1. ", "打开电源，等指示灯亮起来再继续。\n2. ", "按下按钮"], ["请按下面的步骤来操作这台机器：\n", "1. 打开电源，等指示灯亮起来再继续。\n", "2. 按下按钮"]),
        (["The price went up to 3.", "5 dollars a piece. Nobody ", "bought any."], ["The price went up to 3.5 dollars a piece. ", "Nobody bought any."]),
        # Text without an end is not kept until it no longer fits in a call.
        (["word " * 50, "word " * 50, "end"], ["word " * 100, "end"]),
    ],
)
def test_sentences_are_kept_together(pieces: list[str], calls: list[str]) -> None:
    assert _read(pieces) == calls


def test_other_models_get_the_answer_as_it_comes() -> None:
    pieces = ["You", " are welcome. And ", "thanks"]
    assert _read(pieces, whole=False) == pieces
    assert _read(pieces, whole=False, over=16) == ["You are welcome. And ", "thanks"]


@pytest.mark.parametrize("whole", [True, False])
def test_what_is_said_around_a_thought_does_not_run_together(whole: bool) -> None:
    pieces = ["Let me look", "<think>", "Which page was it?", "</think>", "It arrives on Tuesday"]
    assert _read(pieces, whole=whole, over=100) == ["Let me look\nIt arrives on Tuesday"]


@pytest.mark.parametrize(
    ("text", "spoken"),
    [
        ("<think>Which day?</think>On Tuesday", "On Tuesday"),
        ("Which day?</think>\n\nOn Tuesday", "On Tuesday"),
        ("One <THINK>two?</THINK> three", "One three"),
        ("<think>The model was cut off here", ""),
        ("1 < 2 and <b>bold</b>", "1 < 2 and <b>bold</b>"),
    ],
)
def test_a_whole_answer_is_read_without_the_thought(text: str, spoken: str) -> None:
    assert clean_tts_text(text) == spoken
    assert "".join(_read([text], whole=False)).split() == spoken.split()
