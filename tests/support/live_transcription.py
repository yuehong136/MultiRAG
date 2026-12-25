"""A stand-in for OpenAI's live transcription sessions, on a real WebSocket.

The events, their order, the refusals and the close codes are those recorded from OpenAI on 2026-12-24.
"""

import asyncio
import base64
import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from websockets.asyncio.server import ServerConnection, serve

# A tenth of a second of 24 kHz, 16-bit, mono sound.
PIECE = base64.b64encode(bytes(4800)).decode()
# The same length of something to hear, for sessions with voice detection.
SOUND = base64.b64encode(b"\x10\x20" * 2400).decode()


class Service:
    """OpenAI's transcription sessions, as far as the gateway can tell the difference."""

    def __init__(self, *, key: str = "upstream-key", known: tuple[str, ...] = ("gpt-live-transcribe",)) -> None:
        self.key, self.known = key, known
        self.handshakes: list[Any] = []
        self.events: list[dict[str, Any]] = []
        # What the service does when it is told to commit: "answer", "vanish", "expire", "forbid" or "fail".
        self.on_commit = "answer"
        # Voice detection of the session, as it asked for it.
        self.detection: dict[str, Any] | None = None

    async def __call__(self, connection: ServerConnection) -> None:
        assert connection.request is not None
        self.handshakes.append(connection.request)
        if connection.request.headers.get("authorization") != f"Bearer {self.key}":
            await self._say(connection, "error", error={"type": "invalid_request_error", "code": "invalid_api_key", "message": "Incorrect API key provided: sk-secret-of-the-provider", "param": None})
            await connection.close(3000, "invalid_request_error.invalid_api_key")
            return
        await self._say(connection, "session.created", session={"type": "transcription", "id": "sess_service", "audio": {"input": {"transcription": None}}})
        pieces, item = 0, 0
        clock, began, quiet = 0, None, 0
        async for message in connection:
            event = json.loads(message)
            self.events.append(event)
            if event["type"] == "session.update":
                model = event["session"]["audio"]["input"]["transcription"]["model"]
                if model not in self.known:
                    await self._say(connection, "error", error={"type": "invalid_request_error", "code": "model_not_found", "message": f"The model `{model}` does not exist", "param": None})
                    continue
                self.detection = event["session"]["audio"]["input"].get("turn_detection")
                await self._say(connection, "session.updated", session=event["session"])
            elif event["type"] == "input_audio_buffer.append" and self.detection is not None:
                heard, name = any(base64.b64decode(event["audio"])), f"item_{item}"
                clock += 100
                if heard and began is None:
                    # As OpenAI documents its times: the padding belongs to the start, the silence waited for to the end.
                    began = max(clock - 100 - self.detection["prefix_padding_ms"], 0)
                    await self._say(connection, "input_audio_buffer.speech_started", audio_start_ms=began, item_id=name)
                quiet = 0 if heard else quiet + 100
                if began is not None and quiet >= self.detection["silence_duration_ms"]:
                    await self._say(connection, "input_audio_buffer.speech_stopped", audio_end_ms=clock, item_id=name)
                    await self._say(connection, "input_audio_buffer.committed", item_id=name)
                    usage = {"type": "duration", "seconds": (clock - began + 999) // 1000}
                    await self._say(connection, "conversation.item.input_audio_transcription.completed", item_id=name, transcript=f"sentence {item}", usage=usage)
                    began, item = None, item + 1
            elif event["type"] == "input_audio_buffer.append":
                pieces += 1
                await self._say(connection, "conversation.item.input_audio_transcription.delta", item_id=f"item_{item}", delta=f"word{pieces} ")
            elif event["type"] == "input_audio_buffer.commit":
                if self.on_commit == "vanish":
                    connection.transport.abort()
                    return
                if self.on_commit == "expire":
                    await self._say(
                        connection, "error", error={"type": "invalid_request_error", "code": "session_expired", "message": "Your session hit the maximum duration of 60 minutes.", "param": None}
                    )
                    await connection.close(4000, "invalid_request_error.session_expired")
                    return
                if self.on_commit == "forbid":
                    await connection.close(1008, "not allowed")
                    return
                if not pieces:
                    await self._say(connection, "error", error={"type": "invalid_request_error", "code": "input_audio_buffer_commit_empty", "message": "buffer too small", "param": None})
                    continue
                name = f"item_{item}"
                await self._say(connection, "input_audio_buffer.committed", item_id=name)
                if self.on_commit == "fail":
                    await self._say(connection, "conversation.item.input_audio_transcription.failed", item_id=name, error={"type": "server_error", "message": "try again"})
                else:
                    await self._say(connection, "conversation.item.input_audio_transcription.completed", item_id=name, transcript="words", usage={"type": "duration", "seconds": pieces})
                pieces, item = 0, item + 1

    async def _say(self, connection: ServerConnection, kind: str, **said: Any) -> None:
        await connection.send(json.dumps({"type": kind, "event_id": "event_service", **said}))

    @property
    def models(self) -> list[str]:
        return [event["session"]["audio"]["input"]["transcription"]["model"] for event in self.events if event["type"] == "session.update"]


@asynccontextmanager
async def listening(service: Callable[[ServerConnection], Awaitable[None]]) -> AsyncIterator[str]:
    """The service on a port of its own; yields the root it is registered with."""
    async with serve(service, "127.0.0.1", 0) as server:
        yield f"http://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/v1"


@contextmanager
def listening_in_a_thread(service: Callable[[ServerConnection], Awaitable[None]]) -> Iterator[str]:
    """The same for a caller without an event loop of its own."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="transcription-service", daemon=True)
    thread.start()
    running = listening(service)
    try:
        yield asyncio.run_coroutine_threadsafe(running.__aenter__(), loop).result(10)
        asyncio.run_coroutine_threadsafe(running.__aexit__(None, None, None), loop).result(10)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
