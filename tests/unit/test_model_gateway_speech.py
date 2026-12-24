"""Texts read aloud: OpenAI's SDK on one side, a controlled ``audio/speech`` service or a speaking session on the other.

The answers of the endpoint are the ones OpenAI's service gave on 2026-12-24, shortened. The session is
``tests.support.spoken``.
"""

import asyncio
import base64
import dataclasses
import io
import json
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import av
import httpx
import openai
import pytest

from api.model_gateway import loops, realtime, speech
from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.errors import GatewayError
from api.model_gateway.health import CREDENTIAL, HEALTHY, MODEL_GONE, UNHEALTHY, HealthChecker, HealthTarget
from api.model_gateway.pricing import ModelPrice, Rates, default_table
from api.model_gateway.router import Router
from api.model_gateway.store import PublicModel, ResolvedModel
from common.app_config import ModelGatewayConfig
from common.speech_audio import CONTENT_TYPES
from tests.support.live_transcription import listening, listening_in_a_thread
from tests.support.model_gateway import QUIET
from tests.support.served import served
from tests.support.spoken import SECONDS_PER_CHARACTER, SpeechService
from tests.unit.test_model_gateway_health import Store
from tests.unit.test_model_gateway_image_edits import _sdk
from tests.unit.test_model_gateway_relay import AUTH, Chunks, Gateway

URL = "/v1/audio/speech"
VOICE_ID, BACKUP_ID = "5" * 32, "6" * 32
_TEXT = "订单已发货。It ships on Tuesday."
_SOUND = b"\xff\xf3\xc4\xc4" + bytes(range(256)) * 8
_EVENTS = (
    b'data: {"type":"speech.audio.delta","audio":"//PExA=="}\n\n'
    b'data: {"type":"speech.audio.delta","audio":"AAECAw=="}\n\n'
    b'data: {"type":"speech.audio.done","usage":{"input_tokens":17,"output_tokens":127,"total_tokens":144}}\n\n'
)
_PER_CHARACTER = Decimal("0.000015")
_BY_LENGTH = ModelPrice(base=Rates(input=Decimal(0)), per_character=_PER_CHARACTER)
_BY_TOKENS = ModelPrice(base=Rates(input=Decimal("0.0000006"), output=Decimal("0.0000024"), output_audio=Decimal("0.00002")))


def _model(
    model_id: str = VOICE_ID, root: str = "http://upstream.test/v1", upstream_name: str = "tts-served", *, speaks: bool = False, price: ModelPrice | None = _BY_LENGTH, **extra: Any
) -> ResolvedModel:
    return ResolvedModel(model_id, "voice", "tts", UpstreamTarget(model_id, "OpenAI", upstream_name, root, "upstream-key", speaks_in_session=speaks), price=price, **extra)


def _speaker(root: str, model_id: str = VOICE_ID, **extra: Any) -> ResolvedModel:
    return _model(model_id, root, "gpt-realtime-2.1-mini", speaks=True, price=_BY_TOKENS, **extra)


def _gateway(handler: Callable[[httpx.Request], httpx.Response] | None, *models: ResolvedModel, **settings: Any) -> Gateway:
    gateway = Gateway(handler or (lambda request: httpx.Response(500)), **settings)
    gateway.store.models["voice"] = list(models) if len(models) > 1 else (models or (_model(),))[0]
    gateway.store.caller = dataclasses.replace(gateway.store.caller, allowed_model_ids=gateway.store.caller.allowed_model_ids | {VOICE_ID, BACKUP_ID})
    return gateway


def _ask(gateway: Gateway, **fields: Any) -> httpx.Response:
    return gateway.call("POST", URL, headers=AUTH, json={"model": "voice", "input": _TEXT, "voice": "marin", **fields})


def _sound(body: bytes = _SOUND, content_type: str = "audio/mpeg") -> Callable[[httpx.Request], httpx.Response]:
    pieces = [body[index : index + 500] for index in range(0, len(body), 500)]
    return lambda request: httpx.Response(200, headers={"content-type": content_type}, stream=Chunks(pieces))


def _seconds(sound: bytes) -> float:
    """How long a sound file plays, whatever its format."""
    with av.open(io.BytesIO(sound)) as opened:
        stream = opened.streams.audio[0]
        return sum(frame.samples for frame in opened.decode(stream)) / stream.codec_context.sample_rate


def _events(body: bytes) -> list[dict[str, Any]]:
    """The events of a stream, which are data lines alone and end with OpenAI's word for it."""
    lines = body.decode().split("\n\n")
    assert lines[-2:] == ["data: [DONE]", ""]
    return [json.loads(line.removeprefix("data: ")) for line in lines[:-2]]


@contextmanager
def _over_a_socket(gateway: Gateway) -> Iterator[httpx.Client]:
    """The gateway on its real server, where a broken answer is one; its logs are complete once this is left."""
    with served(gateway.app, ModelGatewayConfig(**{**QUIET, "enabled": True, "http_port": 0})) as port:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=AUTH, timeout=30) as client:
            yield client


@pytest.fixture
def service() -> SpeechService:
    return SpeechService()


@pytest.fixture
def root(service: SpeechService) -> Iterator[str]:
    with listening_in_a_thread(service) as address:
        yield address


# --- a service with the endpoint


def test_a_text_reaches_the_service_as_it_was_sent_and_the_sound_comes_back_byte_for_byte():
    gateway = _gateway(_sound())
    extra = {"instructions": "Calm.", "speed": 1.25, "a_field_of_next_year": {"kept": True}}

    with _sdk(gateway) as (client, caller):
        with client.audio.speech.with_streaming_response.create(model="voice", voice="marin", input=_TEXT, response_format="mp3", extra_body=extra) as answer:
            heard = answer.read()
        asked = json.loads(caller.sent[0].content)

    assert (heard, answer.headers["content-type"], answer.headers["cache-control"]) == (_SOUND, "audio/mpeg", "no-cache")
    (sent,) = gateway.upstream_requests
    assert str(sent.url) == "http://upstream.test/v1/audio/speech" and sent.headers["authorization"] == "Bearer upstream-key"
    assert json.loads(sent.content) == {**asked, "model": "tts-served"}
    record = gateway.only_record()
    assert (record.endpoint, record.model, record.upstream_model_name, record.status_code, record.error_type, record.stream) == ("audio.speech", "voice", "tts-served", 200, None, False)
    # The sound says nothing of its cost; the length of the text is known, and nothing of the text is kept.
    assert (record.cost, record.usage.details) == (len(_TEXT) * _PER_CHARACTER, {"input_characters": len(_TEXT)})
    assert record.first_token_ms is not None and "Tuesday" not in repr(record)


@pytest.mark.parametrize("ending", [b"data: [DONE]\n\n", b""], ids=["done", "closed by the service"])
def test_speech_as_events_is_passed_on_as_it_comes_and_its_usage_is_logged(ending: bytes):
    gateway = _gateway(_sound(_EVENTS + ending, "text/event-stream; charset=utf-8"), _model(price=_BY_TOKENS))

    answer = _ask(gateway, stream_format="sse")

    assert (answer.content, answer.headers["content-type"]) == (_EVENTS + ending, "text/event-stream; charset=utf-8")
    record = gateway.only_record()
    assert (record.stream, record.status_code, record.error_type) == (True, 200, None)
    # The endpoint does not say what its tokens are: they are the sound.
    assert (record.usage.prompt_tokens, record.usage.completion_tokens, record.usage.output_audio_tokens) == (17, 127, 127)
    assert record.cost == 17 * Decimal("0.0000006") + 127 * Decimal("0.00002")


def test_the_cost_of_sound_without_usage_is_unknown_where_tokens_are_charged():
    gateway = _gateway(_sound(), _model(price=_BY_TOKENS))

    _ask(gateway)

    record = gateway.only_record()
    assert (record.usage.source, record.usage.total_tokens, record.cost) == ("unavailable", None, None)
    assert record.usage.details == {"input_characters": len(_TEXT)}


def test_the_services_refusal_is_its_own_and_costs_nothing():
    refusal = {"error": {"message": "Invalid value: 'nobody'.", "type": "invalid_request_error", "param": "voice", "code": "invalid_value"}}
    gateway = _gateway(lambda request: httpx.Response(400, json=refusal))

    with _sdk(gateway) as (client, _caller), pytest.raises(openai.BadRequestError) as raised:
        client.audio.speech.create(model="voice", voice="nobody", input=_TEXT)

    assert (raised.value.code, raised.value.param) == ("invalid_value", "voice")
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code, record.cost) == (400, "upstream_rejected", "invalid_value", None)


class _Breaking(httpx.AsyncByteStream):
    """An answer whose service goes away after the first of it."""

    def __init__(self, first: bytes) -> None:
        self._first = first

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first
        await asyncio.sleep(0.05)
        raise httpx.ReadError("gone")


@pytest.mark.parametrize("events", [False, True], ids=["sound", "events"])
def test_sound_that_ends_early_is_a_broken_answer_and_not_a_short_one(events: bool):
    content_type, first = ("text/event-stream", _EVENTS[:55]) if events else ("audio/mpeg", _SOUND)
    gateway = _gateway(lambda request: httpx.Response(200, headers={"content-type": content_type}, stream=_Breaking(first)))

    with _over_a_socket(gateway) as client, client.stream("POST", URL, json={"model": "voice", "input": _TEXT, "voice": "marin", "stream_format": "sse" if events else "audio"}) as answer:
        heard = b""
        if events:
            # Events have a word for it.
            for piece in answer.iter_raw():
                heard += piece
            assert json.loads(heard.split(b"data: ")[-1])["error"]["code"] == "upstream_unreachable"
        else:
            with pytest.raises(httpx.RemoteProtocolError):
                for piece in answer.iter_raw():
                    heard += piece
            assert heard == _SOUND

    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code) == (200, "upstream_error", "upstream_stream_error")


# --- a model that speaks in a session


def test_a_model_that_speaks_in_a_session_answers_as_the_endpoint_does(service: SpeechService, root: str):
    gateway = _gateway(None, _speaker(root))

    with _sdk(gateway) as (client, _caller):
        with client.audio.speech.with_streaming_response.create(model="voice", voice="cedar", input=_TEXT, instructions="Whisper.", speed=1) as answer:
            heard = answer.read()

    assert answer.headers["content-type"] == "audio/mpeg"
    assert _seconds(heard) == pytest.approx(SECONDS_PER_CHARACTER * len(_TEXT), abs=0.1)
    handshake = service.handshakes[0]
    assert (handshake.path, handshake.headers["authorization"]) == ("/v1/realtime?model=gpt-realtime-2.1-mini", "Bearer upstream-key")
    assert loops.mark(VOICE_ID) in handshake.headers[loops.VISITED_HEADER]
    assert service.texts == [_TEXT]
    assert service.session["audio"]["output"] == {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "cedar", "speed": 1.0}
    assert service.session["instructions"].endswith("Whisper.") and service.session["reasoning"] == {"effort": "minimal"}
    record = gateway.only_record()
    assert (record.endpoint, record.upstream_model_name, record.status_code, record.error_type, record.stream) == ("audio.speech", "gpt-realtime-2.1-mini", 200, None, False)
    assert [attempt.status_code for attempt in record.attempts] == [200] and record.first_token_ms is not None
    spoken = 2 * len(_TEXT)
    assert (record.usage.prompt_tokens, record.usage.completion_tokens, record.usage.output_audio_tokens, record.usage.source) == (100, spoken + 10, spoken, "reported")
    assert record.cost == 100 * Decimal("0.0000006") + 10 * Decimal("0.0000024") + spoken * Decimal("0.00002")
    details = record.usage.details or {}
    assert (details["input_characters"], details["audio_seconds"]) == (len(_TEXT), round(SECONDS_PER_CHARACTER * len(_TEXT), 2)) and "verbatim" not in details
    assert json.loads(json.dumps(details)) == details


@pytest.mark.parametrize("response_format", list(CONTENT_TYPES))
def test_every_format_of_the_endpoint_can_be_asked_for(service: SpeechService, root: str, response_format: str):
    answer = _ask(_gateway(None, _speaker(root)), response_format=response_format)

    assert (answer.status_code, answer.headers["content-type"]) == (200, CONTENT_TYPES[response_format])
    length = len(answer.content) / 48_000 if response_format == "pcm" else _seconds(answer.content)
    assert length == pytest.approx(SECONDS_PER_CHARACTER * len(_TEXT), abs=0.1)


def test_a_session_is_told_of_no_more_than_the_caller_said(service: SpeechService, root: str):
    gateway = _gateway(None, _speaker(root))

    assert gateway.call("POST", URL, headers=AUTH, json={"model": "voice", "input": _TEXT, "voice": None, "speed": None}).status_code == 200

    assert service.session["audio"]["output"] == {"format": {"type": "audio/pcm", "rate": 24000}}


def test_a_session_can_be_heard_as_events(service: SpeechService, root: str):
    gateway = _gateway(None, _speaker(root))

    answer = _ask(gateway, stream_format="sse", response_format="pcm")

    assert answer.headers["content-type"] == "text/event-stream; charset=utf-8"
    *sound, done = _events(answer.content)
    assert {event["type"] for event in sound} == {"speech.audio.delta"} and len(sound) > 1
    heard = b"".join(base64.b64decode(event["audio"]) for event in sound)
    assert len(heard) / 48_000 == pytest.approx(SECONDS_PER_CHARACTER * len(_TEXT))
    assert done == {"type": "speech.audio.done", "usage": {"input_tokens": 100, "output_tokens": 2 * len(_TEXT) + 10, "total_tokens": 2 * len(_TEXT) + 110}}
    record = gateway.only_record()
    assert (record.stream, record.usage.total_tokens) == (True, 2 * len(_TEXT) + 110)


def test_a_long_text_is_read_in_pieces_in_one_session_and_charged_as_one(service: SpeechService, root: str):
    text = "The order ships on Tuesday. " * 90
    gateway = _gateway(None, _speaker(root))

    answer = _ask(gateway, input=text, response_format="pcm")

    assert len(service.handshakes) == 1 and len(service.texts) == 3 and "".join(service.texts) == text
    assert all(len(piece) <= 1000 and piece.endswith("Tuesday. ") for piece in service.texts)
    assert len(answer.content) / 48_000 == pytest.approx(SECONDS_PER_CHARACTER * len(text))
    record = gateway.only_record()
    assert (record.usage.prompt_tokens, record.usage.output_audio_tokens) == (300, 2 * len(text))
    assert "verbatim" not in (record.usage.details or {})


def test_what_is_not_the_text_is_named_in_the_log(service: SpeechService, root: str):
    service.transcript = "Sure! The order has shipped."
    gateway = _gateway(None, _speaker(root))

    assert _ask(gateway).status_code == 200

    assert (gateway.only_record().usage.details or {})["verbatim"] is False


@pytest.mark.parametrize(
    ("asked", "code", "param", "said"),
    [
        ({"voice": "fable"}, "invalid_value", "voice", "Supported values are"),
        ({"speed": 4.0}, "decimal_above_max_value", "speed", "Invalid 'speed': decimal above maximum value."),
    ],
)
def test_what_the_session_refuses_is_a_refusal_of_the_endpoint(service: SpeechService, root: str, asked: dict[str, Any], code: str, param: str, said: str):
    gateway = _gateway(None, _speaker(root))

    answer = _ask(gateway, **asked)

    error = answer.json()["error"]
    assert (answer.status_code, error["code"], error["param"]) == (400, code, param) and said in error["message"]
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code, record.cost) == (400, "upstream_rejected", code, None)


@pytest.mark.parametrize(
    ("asked", "code", "param"),
    [
        ({"input": None}, "missing_required_parameter", "input"),
        ({"input": ["a"]}, "invalid_type", "input"),
        ({"input": ""}, "empty_string", "input"),
        ({"input": " 。。。!\n"}, "empty_string", "input"),
        ({"input": "a" * (speech.MAX_CHARACTERS + 1)}, "string_above_max_length", "input"),
        ({"voice": 5}, "invalid_type", "voice"),
        ({"speed": "fast"}, "invalid_type", "speed"),
        ({"speed": True}, "invalid_type", "speed"),
        ({"instructions": 5}, "invalid_type", "instructions"),
        ({"response_format": "ogg"}, "invalid_value", "response_format"),
        ({"stream_format": "chunks"}, "invalid_value", "stream_format"),
        ({"response_format": {"type": "mp3"}}, "invalid_value", "response_format"),
    ],
)
def test_a_request_that_makes_no_sense_opens_no_session(service: SpeechService, root: str, asked: dict[str, Any], code: str, param: str):
    answer = _ask(_gateway(None, _speaker(root)), **asked)

    error = answer.json()["error"]
    assert (answer.status_code, error["type"], error["code"], error["param"]) == (400, "invalid_request_error", code, param)
    assert service.handshakes == []


@pytest.mark.parametrize(
    ("manner", "status", "code"),
    [("silent", 504, "upstream_timeout"), ("mute", 502, None), ("limit", 429, "rate_limit_exceeded")],
)
def test_a_session_that_makes_no_sound_is_a_failure_with_its_status(service: SpeechService, root: str, manner: str, status: int, code: str | None):
    service.on_ask = manner
    gateway = _gateway(None, _speaker(root), stream_idle_timeout_seconds=1.0, upstream_retries=0)

    answer = _ask(gateway)

    assert answer.status_code == status
    assert code is None or answer.json()["error"]["code"] == code
    assert gateway.only_record().status_code == status


def test_the_providers_key_does_not_show_in_a_refusal(service: SpeechService, root: str):
    service.key = "another-key"
    gateway = _gateway(None, _speaker(root))

    answer = _ask(gateway)

    assert answer.status_code >= 400 and "sk-secret" not in answer.text
    assert "sk-secret" not in repr(gateway.only_record())


def test_a_text_one_deployment_does_not_read_goes_to_the_next(service: SpeechService, root: str):
    service.on_ask = "limit"
    gateway = _gateway(_sound(), _speaker(root, order=1), _model(BACKUP_ID, "http://backup.test/v1", order=2))

    answer = _ask(gateway)

    assert answer.content == _SOUND
    record = gateway.only_record()
    assert ([attempt.status_code for attempt in record.attempts], record.upstream_model_id) == ([429, 200], BACKUP_ID)


@pytest.mark.parametrize("manner", ["vanish", "fail", "cut"])
def test_a_reading_that_stops_half_way_is_a_broken_answer(service: SpeechService, root: str, manner: str):
    service.on_ask, service.from_piece = manner, 1
    text = "The order ships on Tuesday. " * 50
    gateway = _gateway(None, _speaker(root))

    with _over_a_socket(gateway) as client, client.stream("POST", URL, json={"model": "voice", "input": text, "response_format": "pcm"}) as answer:
        assert answer.status_code == 200
        heard = b""
        with pytest.raises(httpx.RemoteProtocolError):
            for piece in answer.iter_raw():
                heard += piece

    assert len(service.texts) == 2 and len(heard) / 48_000 >= SECONDS_PER_CHARACTER * len(service.texts[0])
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code) == (200, "upstream_error", "upstream_stream_error")
    # What was read is charged, and a piece that nothing was said about makes the count an incomplete one.
    assert record.usage.prompt_tokens == (100 if manner == "vanish" else 200) and record.cost
    assert record.usage.source == ("unavailable" if manner == "vanish" else "reported")


@pytest.mark.parametrize("asked", [{"stream_format": "sse"}, {}, {"response_format": "pcm"}], ids=["events", "mp3", "pcm"])
def test_an_answer_ends_with_its_last_byte_and_not_with_the_services_farewell(service: SpeechService, root: str, monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any]):
    hang_up = realtime.hang_up

    async def slowly(session: Any) -> None:
        await asyncio.sleep(1.0)
        await hang_up(session)

    monkeypatch.setattr(realtime, "hang_up", slowly)
    gateway = _gateway(None, _speaker(root))

    with _over_a_socket(gateway) as client:
        began = time.perf_counter()
        with client.stream("POST", URL, json={"model": "voice", "input": _TEXT, **asked}) as answer:
            arrived = [time.perf_counter() for _piece in answer.iter_raw()]
            ended = time.perf_counter()

    assert ended - arrived[-1] < 0.5 and service.closed.is_set()
    record = gateway.only_record()
    assert (record.status_code, record.error_type) == (200, None)
    # Nor does the log count the farewell as time the caller waited.
    assert record.duration_ms < 1000 * (ended - began) + 500


def test_a_caller_that_hangs_up_on_the_last_event_has_everything(service: SpeechService, root: str):
    gateway = _gateway(None, _speaker(root))

    with _over_a_socket(gateway) as client, client.stream("POST", URL, json={"model": "voice", "input": _TEXT, "stream_format": "sse"}) as answer:
        heard = b""
        for piece in answer.iter_raw():
            heard += piece
            if b"[DONE]" in heard:
                break

    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.usage.source) == (200, None, "reported")


def test_a_caller_that_leaves_has_the_reading_broken_off_and_pays_for_what_was_read(service: SpeechService, root: str):
    service.on_ask = "linger"
    gateway = _gateway(None, _speaker(root))

    with _over_a_socket(gateway) as client, client.stream("POST", URL, json={"model": "voice", "input": _TEXT, "response_format": "pcm"}) as answer:
        assert next(answer.iter_raw())

    assert service.events[-1] == {"type": "response.cancel", "response_id": "resp_0"}
    assert service.closed.is_set()
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.usage.output_audio_tokens) == (499, "client_closed", 8)
    assert record.cost and "verbatim" not in (record.usage.details or {})


async def test_the_next_piece_waits_until_most_of_the_last_one_was_taken(service: SpeechService):
    text = "The order ships on Tuesday. " * 90
    async with listening(service) as root:
        answer = await speech.read_aloud(
            _speaker(root).upstream, {"input": text, "response_format": "pcm"}, {"Authorization": "Bearer upstream-key"}, connect_seconds=5.0, silence_seconds=5.0, first_seconds=5.0
        )
        heard, asked = 0, []
        async for piece in answer.aiter_raw():
            heard += len(piece)
            # A caller slower than the service: everything the service has to say meanwhile arrives.
            await asyncio.sleep(0.002)
            asked.append((heard, len(service.texts)))
        await answer.aclose()

    first = len(service.texts[0]) * SECONDS_PER_CHARACTER * 48_000
    assert heard == len(text) * SECONDS_PER_CHARACTER * 48_000
    # A piece is 4.8 MB of sound here. The second was asked for when less than the megabyte that is kept was left of the first.
    begun = next(taken for taken, pieces in asked if pieces == 2)
    assert first - (1 << 20) <= begun <= first
    assert {pieces for taken, pieces in asked if taken < first - (1 << 20)} == {1}


async def test_an_answer_can_be_closed_more_than_once_and_before_it_was_heard(service: SpeechService):
    service.on_ask = "linger"
    async with listening(service) as root:
        answer = await speech.read_aloud(_speaker(root).upstream, {"input": _TEXT}, {"Authorization": "Bearer upstream-key"}, connect_seconds=5.0, silence_seconds=5.0, first_seconds=5.0)
        await answer.aclose()
        await answer.aclose()
        assert isinstance(answer.stream, speech.SpokenAnswer)
        assert answer.stream.usage.output_audio_tokens == 8
        await asyncio.wait_for(service.closed.wait(), 5)


async def test_a_service_that_is_not_there_is_named_as_such():
    upstream = _speaker("http://127.0.0.1:1/v1").upstream
    with pytest.raises(GatewayError) as raised:
        await speech.read_aloud(upstream, {"input": _TEXT}, {}, connect_seconds=5.0, silence_seconds=5.0, first_seconds=5.0)
    assert raised.value.code == "upstream_unreachable"


async def test_a_voice_in_a_session_is_checked_by_opening_one_and_saying_nothing(service: SpeechService):
    async with listening(service) as root, httpx.AsyncClient() as client:
        here = _speaker(root).upstream
        targets = [
            HealthTarget("tenant-1", name, "tts", dataclasses.replace(here, model_id=name, **changed))
            for name, changed in (("a", {}), ("b", {"model_name": "gpt-realtime-9"}), ("c", {"api_key": "wrong"}))
        ]
        store = Store(targets)
        await HealthChecker(client, store, Router(), interval_seconds=300.0).run_once()

    assert service.events == []
    found = {result.model_id: (result.status, result.status_code) for result in store.recorded}
    assert found["a"] == (HEALTHY, 200) and found["b"][0] == found["c"][0] == UNHEALTHY
    reasons = {result.model_id: result.failure_class for result in store.recorded}
    assert (reasons["b"], reasons["c"]) == (MODEL_GONE, CREDENTIAL)


def test_models_endpoint_says_which_models_speak():
    gateway = _gateway(None)

    async def listed(caller: Any) -> list[PublicModel]:
        return [PublicModel("voice", 1700000000, endpoints=("tts",))]

    gateway.store.visible_models = listed  # type: ignore[method-assign]

    (model,) = gateway.call("GET", "/v1/models", headers=AUTH).json()["data"]
    assert model["architecture"] == {"modality": "text->speech", "input_modalities": ["text"], "output_modalities": ["speech"]}


def test_the_prices_of_the_models_openai_recommends_for_speech_are_known():
    table = default_table()

    for name, text, sound in (("gpt-realtime-2.1-mini", "0.0000006", "0.00002"), ("gpt-realtime-2.1", "0.000004", "0.000064")):
        price = table.lookup("OpenAI", name)
        assert price is not None and price.by_tokens
        assert (price.base.input, price.base.output_audio) == (Decimal(text), Decimal(sound))
