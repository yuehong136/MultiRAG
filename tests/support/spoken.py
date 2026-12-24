"""A stand-in for the speech of OpenAI's Realtime sessions, on a real WebSocket.

The events, their order, the refusals and the close codes are those recorded from OpenAI on 2026-12-24. The "speech"
is a tone, a tenth of a second for each character of the text.
"""

import array
import asyncio
import base64
import contextlib
import json
import math
from typing import Any
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

VOICES = ("alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar")
SECONDS_PER_CHARACTER = 0.1
_RATE = 24_000
# What the service sends at once: four tenths of a second.
_CHUNK = int(0.4 * _RATE) * 2


# One wave of 400 Hz.
_WAVE = array.array("h", (int(8000 * math.sin(2 * math.pi * index / 60)) for index in range(60))).tobytes()


def tone(seconds: float) -> bytes:
    """16-bit mono sound of this length."""
    length = 2 * round(seconds * _RATE)
    return (_WAVE * (length // len(_WAVE) + 1))[:length]


class SpeechService:
    """OpenAI's speaking sessions, as far as their caller can tell the difference."""

    def __init__(self, *, key: str = "upstream-key", known: tuple[str, ...] = ("gpt-realtime-2.1-mini", "gpt-realtime-2.1")) -> None:
        self.key, self.known = key, known
        self.handshakes: list[Any] = []
        self.events: list[dict[str, Any]] = []
        # What happens to a text: "read"; "mute" makes no sound; "linger" speaks a chunk and waits to be cancelled;
        # "vanish", "fail" and "cut" do so after a chunk; "silent" says nothing at all; "limit" refuses it at once.
        self.on_ask = "read"
        # Which of the texts asked for in a session it happens to; the ones before are read.
        self.from_piece = 0
        # What the service says it spoke, when that is not the text.
        self.transcript: str | None = None
        self.closed = asyncio.Event()

    @property
    def texts(self) -> list[str]:
        """The texts the service was given to read."""
        return [json.loads(event["response"]["input"][0]["content"][0]["text"])["response_text"] for event in self.events if event["type"] == "response.create"]

    @property
    def session(self) -> dict[str, Any]:
        """What it was told once about how to read."""
        (update,) = [event["session"] for event in self.events if event["type"] == "session.update"]
        return update

    async def __call__(self, connection: ServerConnection) -> None:
        assert connection.request is not None
        self.handshakes.append(connection.request)
        try:
            if connection.request.headers.get("authorization") != f"Bearer {self.key}":
                await self._refuse(connection, "invalid_api_key", "Incorrect API key provided: sk-secret-of-the-provider")
                await connection.close(3000, "invalid_request_error.invalid_api_key")
                return
            (model,) = parse_qs(urlsplit(connection.request.path).query)["model"]
            if model not in self.known:
                await self._refuse(connection, "model_not_found", f"The model `{model}` does not exist or you do not have access to it.")
                await connection.close(4000, "invalid_request_error.model_not_found")
                return
            await self._say(connection, "session.created", session={"type": "realtime", "model": model})
            await self._attend(connection)
        except ConnectionClosed:
            pass
        finally:
            self.closed.set()

    async def _attend(self, connection: ServerConnection) -> None:
        reading: asyncio.Task[None] | None = None
        asked = 0
        async for message in connection:
            event = json.loads(message)
            self.events.append(event)
            if event["type"] == "session.update":
                output = event["session"]["audio"]["output"]
                voice, speed = output.get("voice"), output.get("speed", 1.0)
                if isinstance(voice, str) and voice not in VOICES:
                    await self._refuse(connection, "invalid_value", f"Invalid value: '{voice}'. Supported values are: 'alloy' and 'marin'.", "session.audio.output.voice")
                elif speed > 1.5:
                    message = "Invalid 'session.audio.output.speed': decimal above maximum value. Expected a value <= 1.5."
                    await self._refuse(connection, "decimal_above_max_value", message, "session.audio.output.speed")
                else:
                    await self._say(connection, "session.updated", session=event["session"])
            elif event["type"] == "response.create":
                text = json.loads(event["response"]["input"][0]["content"][0]["text"])["response_text"]
                reading = asyncio.create_task(self._read(connection, f"resp_{asked}", text, self.on_ask if asked >= self.from_piece else "read"))
                asked += 1
            elif event["type"] == "response.cancel":
                assert reading is not None
                if reading.done():
                    await self._refuse(connection, "response_cancel_not_active", "Cancellation failed: no active response found")
                    continue
                reading.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reading
                await self._done(connection, event["response_id"], "cancelled", 4)
        if reading is not None:
            reading.cancel()

    async def _read(self, connection: ServerConnection, response_id: str, text: str, manner: str) -> None:
        if manner == "limit":
            await self._refuse(connection, "rate_limit_exceeded", "Rate limit reached for the model of org-secret.", kind="rate_limit_error")
            return
        await self._say(connection, "response.created", response={"id": response_id, "status": "in_progress"})
        if manner == "silent":
            return
        sound = b"" if manner == "mute" else tone(SECONDS_PER_CHARACTER * len(text))
        for start in range(0, len(sound), _CHUNK):
            await self._say(connection, "response.output_audio.delta", response_id=response_id, delta=base64.b64encode(sound[start : start + _CHUNK]).decode())
            if manner == "linger":
                await asyncio.Event().wait()
            if manner == "vanish":
                connection.transport.abort()
                return
            if manner in ("fail", "cut"):
                error = {"type": "server_error", "code": "server_error", "message": "The server had an error"}
                details = {"type": "failed", "error": error} if manner == "fail" else {"type": "incomplete", "reason": "max_output_tokens"}
                await self._done(connection, response_id, str(details["type"]), 4, details)
                return
        await self._say(connection, "response.output_audio_transcript.done", response_id=response_id, transcript=self.transcript or text)
        await self._done(connection, response_id, "completed", len(text))

    async def _done(self, connection: ServerConnection, response_id: str, status: str, spoken: int, details: dict[str, Any] | None = None) -> None:
        """The end of a response: 100 tokens of instructions and text, two of sound for each character and a token for each word it wrote."""
        usage = {
            "input_tokens": 100,
            "output_tokens": 2 * spoken + 10,
            "total_tokens": 2 * spoken + 110,
            "input_token_details": {"text_tokens": 100, "audio_tokens": 0, "cached_tokens": 0},
            "output_token_details": {"text_tokens": 10, "audio_tokens": 2 * spoken},
        }
        await self._say(connection, "response.done", response={"id": response_id, "status": status, "status_details": details, "usage": usage})

    async def _refuse(self, connection: ServerConnection, code: str, message: str, param: str | None = None, *, kind: str = "invalid_request_error") -> None:
        await self._say(connection, "error", error={"type": kind, "code": code, "message": message, "param": param})

    async def _say(self, connection: ServerConnection, kind: str, **said: Any) -> None:
        await connection.send(json.dumps({"type": kind, "event_id": "event_service", **said}))
