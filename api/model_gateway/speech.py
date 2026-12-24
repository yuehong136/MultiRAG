"""Speech for a caller of OpenAI's ``/v1/audio/speech`` from a model that speaks in a session.

Services with the endpoint are relayed like any other call. OpenAI's own current models are not on it: they speak in
a session of its Realtime API (see ``common.realtime_speech``). For them the gateway opens the session, has the text
read there and answers as the endpoint would: with the audio file as it is spoken, in the format asked for, or with
``speech.audio.*`` events.

The answer starts with the first sound. Until then a refusal is an ordinary refusal, with its status, and another
deployment may be tried; the first sound comes a second or two after the request, so nobody waits for the whole text.

The model speaks several times faster than its speech plays, and a player takes it only as fast as it plays. The
sound is therefore kept here as it comes: a session whose messages are left lying is cut by its service. What is kept
is bounded by asking for the next piece of a long text only when most of the last one has been taken.
"""

import asyncio
import base64
import contextlib
import dataclasses
import json
import logging
import math
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from api.model_gateway import errors, realtime
from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.errors import GatewayError
from api.model_gateway.usage import AUDIO_SECONDS, UNAVAILABLE, VERBATIM, Usage, speech_usage
from common.realtime_speech import Reading, SpeechRefused, has_words
from common.speech_audio import CONTENT_TYPES, DEFAULT_FORMAT, SoundEncoder

logger = logging.getLogger(__name__)

EVENTS = "sse"
_STREAM_FORMATS = ("audio", EVENTS)
# How much finished sound may wait for the caller before the next piece of the text is asked for.
_KEPT_BYTES = 1 << 20
# A session lasts an hour at most, and it lasts as long as the caller listens. A text of this length plays within the
# hour in Chinese too, at four or five characters a second.
MAX_CHARACTERS = 15_000
# What the service calls the fields of a request, in the terms of the endpoint the caller used.
_FIELDS = (("session.audio.output.", ""), ("session.", ""), ("voice_id", "voice"))


@dataclass(frozen=True, slots=True)
class _Asked:
    """A request of the endpoint, checked as far as the gateway has to understand it."""

    text: str
    response_format: str
    events: bool
    voice: str | dict[str, Any] | None
    speed: float | None
    style: str | None


def _one_of(payload: Mapping[str, Any], name: str, allowed: tuple[str, ...]) -> str:
    value = payload.get(name)
    if value is None:
        return allowed[0]
    if value not in allowed:
        listed = " and ".join((", ".join(f"'{item}'" for item in allowed[:-1]), f"'{allowed[-1]}'"))
        raise errors.invalid_request(f"Invalid value: '{value}'. Supported values are: {listed}.", param=name, code="invalid_value")
    return str(value)


def _wrong_type(name: str, expected: str) -> GatewayError:
    return errors.invalid_request(f"Invalid type for '{name}': expected {expected}.", param=name, code="invalid_type")


def _asked(payload: Mapping[str, Any]) -> _Asked:
    """Read a request, with OpenAI's codes for what is wrong with it. Which voices and speeds there are is the service's to say."""
    text, voice, speed, style = (payload.get(name) for name in ("input", "voice", "speed", "instructions"))
    if text is None:
        raise errors.invalid_request("Missing required parameter: 'input'.", param="input", code="missing_required_parameter")
    if not isinstance(text, str):
        raise _wrong_type("input", "a string")
    if not has_words(text):
        raise errors.invalid_request("Invalid 'input': there are no words to read in it.", param="input", code="empty_string")
    if len(text) > MAX_CHARACTERS:
        raise errors.invalid_request(f"Invalid 'input': at most {MAX_CHARACTERS} characters are read in one request, and this text has {len(text)}.", param="input", code="string_above_max_length")
    if voice is not None and not isinstance(voice, str | dict):
        raise _wrong_type("voice", "the name of a voice or an object with its id")
    if speed is not None and (isinstance(speed, bool) or not isinstance(speed, int | float) or not math.isfinite(speed)):
        raise _wrong_type("speed", "a number")
    if style is not None and not isinstance(style, str):
        raise _wrong_type("instructions", "a string")
    return _Asked(
        text=text,
        response_format=_one_of(payload, "response_format", (DEFAULT_FORMAT, *(name for name in CONTENT_TYPES if name != DEFAULT_FORMAT))),
        events=_one_of(payload, "stream_format", _STREAM_FORMATS) == EVENTS,
        voice=voice,
        speed=float(speed) if speed is not None else None,
        style=style,
    )


def _event(said: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(said, separators=(",", ":")).encode("ascii") + b"\n\n"


def _in_the_callers_terms(text: str) -> str:
    for theirs, ours in _FIELDS:
        text = text.replace(theirs, ours)
    return text


def _refusal(refused: SpeechRefused) -> httpx.Response:
    """The service's refusal as the endpoint would have answered it."""
    said = refused.error
    param = said.get("param")
    error = {
        "message": _in_the_callers_terms(str(said.get("message") or refused)),
        "type": said.get("type") or "invalid_request_error",
        "param": _in_the_callers_terms(param) if isinstance(param, str) else None,
        "code": said.get("code"),
    }
    return httpx.Response(refused.status_code, json={"error": error})


class SpokenAnswer(httpx.AsyncByteStream):
    """The body of an answer that is being spoken, as a response of the service would stream it.

    Closing it before its end is how a caller hangs up: the reading is broken off, and the service says what it cost.
    """

    def __init__(self, service: ClientConnection, asked: _Asked, reading: Reading, *, silence_seconds: float) -> None:
        self._service, self._reading = service, reading
        self._encoder = SoundEncoder(asked.response_format)
        self._events = asked.events
        self._characters = len(asked.text)
        self._silence = silence_seconds
        # What has been made and not been taken: pieces of the body, then ``None`` for its end or the reason it has none.
        self._made: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        self._kept = 0
        self._room = asyncio.Event()
        self._room.set()
        self._first: bytes | None = None
        # The text was read to its end; the caller has hung up or has everything.
        self._finished = self._closed = False
        # The last of the body has been handed over, and nothing is left but to close the session.
        self.delivered = False
        self._speaking = asyncio.create_task(self._speak())

    @property
    def usage(self) -> Usage:
        facts: dict[str, Any] = {AUDIO_SECONDS: self._reading.seconds}
        if self._finished and not self._reading.verbatim:
            facts[VERBATIM] = False
        known = speech_usage(self._reading.usage, characters=self._characters, facts=facts)
        # What is known is charged; when it is not all, the log and the daily sums say so.
        return known if self._reading.accounted else dataclasses.replace(known, source=UNAVAILABLE.source)

    async def begin(self, seconds: float) -> None:
        """Wait for the first of the body. Raises what kept the service from making any."""
        async with asyncio.timeout(seconds):
            first = await self._made.get()
        if isinstance(first, Exception):
            raise first
        self._first = first

    async def __aiter__(self) -> AsyncIterator[bytes]:
        item: bytes | Exception | None = self._first
        self._first = None
        while item is not None:
            if isinstance(item, SpeechRefused):
                # The answer has begun: it is one that broke off, whatever the service's reason.
                logger.warning("model gateway: a reading was broken off by its service (%s)", item.code)
                raise httpx.ReadError("The service did not finish the text.")
            if isinstance(item, Exception):
                raise item
            self._kept -= len(item)
            if self._kept < _KEPT_BYTES:
                self._room.set()
            # The end was put down together with the last piece, so it is all that is left behind it.
            self.delivered = self._finished and self._made.qsize() == 1
            yield item
            item = await self._made.get()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        breaking_off = self._reading.stop()
        try:
            if breaking_off is not None:
                async with asyncio.timeout(realtime.SETTLE_SECONDS):
                    await self._service.send(breaking_off)
                    await asyncio.shield(self._speaking)
        except (TimeoutError, ConnectionClosed):
            logger.debug("model gateway: a reading ended without a word about its cost")
        finally:
            self._speaking.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._speaking
            self._encoder.close()
            await realtime.hang_up(self._service)

    async def _speak(self) -> None:
        """Have the text read, piece by piece, and keep what comes of it."""
        try:
            await self._service.send(self._reading.opening())
            while (ask := self._reading.ask()) is not None:
                await self._service.send(ask)
                while self._reading.speaking:
                    async with asyncio.timeout(self._silence):
                        message = await self._service.recv()
                    sound = self._reading.hear(message)
                    if sound and not self._closed:
                        self._keep(await asyncio.to_thread(self._encoder.feed, sound))
                if not self._closed:
                    await self._room.wait()
            if self._closed:
                return
            if not self._reading.seconds:
                raise SpeechRefused({"type": "server_error", "message": "The model service made no sound."})
            self._keep(await asyncio.to_thread(self._encoder.finish))
            self._finished = True
            if self._events:
                used = self.usage
                counts = {"input_tokens": used.prompt_tokens, "output_tokens": used.completion_tokens, "total_tokens": used.total_tokens}
                self._put(_event({"type": "speech.audio.done", "usage": counts}) + b"data: [DONE]\n\n")
            self._made.put_nowait(None)
        except TimeoutError:
            self._made.put_nowait(httpx.ReadTimeout("The service fell silent."))
        except ConnectionClosed:
            self._made.put_nowait(httpx.ReadError("The service closed the session."))
        except SpeechRefused as refused:
            self._made.put_nowait(refused)
        except Exception as problem:
            logger.exception("model gateway: a reading failed")
            self._made.put_nowait(httpx.ReadError(type(problem).__name__))

    def _keep(self, encoded: bytes) -> None:
        if encoded:
            self._put(_event({"type": "speech.audio.delta", "audio": base64.b64encode(encoded).decode("ascii")}) if self._events else encoded)

    def _put(self, piece: bytes) -> None:
        self._kept += len(piece)
        if self._kept >= _KEPT_BYTES:
            self._room.clear()
        self._made.put_nowait(piece)


async def read_aloud(upstream: UpstreamTarget, payload: Mapping[str, Any], headers: Mapping[str, str], *, connect_seconds: float, silence_seconds: float, first_seconds: float) -> httpx.Response:
    """Answer a request of ``/v1/audio/speech`` with a model that speaks in a session.

    The response is what a service with the endpoint would have sent: a refusal, or a body that is still being spoken.
    Raises a ``GatewayError`` when the service cannot be reached, does not answer, or the request makes no sense.
    """
    asked = _asked(payload)
    reading = Reading(asked.text, model=upstream.model_name, voice=asked.voice, speed=asked.speed, style=asked.style)
    try:
        service, _ = await realtime.open_session(upstream.realtime_url(), headers, connect_seconds=connect_seconds, answer_seconds=silence_seconds)
    except realtime.ServiceRefused as refused:
        status = refused.status_code if refused.status_code >= 400 else 502
        return httpx.Response(status, json=refused.as_error().body())
    answer = SpokenAnswer(service, asked, reading, silence_seconds=silence_seconds)
    try:
        await answer.begin(first_seconds)
    except BaseException as problem:
        await answer.aclose()
        if isinstance(problem, SpeechRefused):
            return _refusal(problem)
        if isinstance(problem, TimeoutError | httpx.TimeoutException):
            raise errors.upstream_timeout() from None
        if isinstance(problem, httpx.HTTPError):
            raise errors.upstream_unreachable() from None
        raise
    content_type = "text/event-stream; charset=utf-8" if asked.events else CONTENT_TYPES[asked.response_format]
    return httpx.Response(200, headers={"content-type": content_type}, stream=answer)
