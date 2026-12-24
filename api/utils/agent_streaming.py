"""Agent streaming responses own their iterators until cleanup completes."""

import asyncio
import time
from collections.abc import AsyncIterable, Awaitable, Callable, Generator
from contextlib import suppress
from typing import Any

from anyio import CancelScope
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Message, Receive, Scope, Send

# An SSE comment line: a client's parser drops it, a proxy sees the connection is in use. A tool or a
# model can leave an Agent stream silent for a minute or more. The line and the interval are those of
# upstream RAGFlow's chat stream.
KEEP_ALIVE_FRAME = b": keep-alive\n\n"
KEEP_ALIVE_SECONDS = 15.0


class AgentStreamingResponse(StreamingResponse):
    def __init__(
        self,
        content: AsyncIterable[Any],
        *,
        close_callback: Callable[[], Awaitable[None]] | None = None,
        keep_alive_seconds: float | None = KEEP_ALIVE_SECONDS,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self.close_callback = close_callback
        # A comment line means something only to an event stream.
        self.keep_alive_seconds = keep_alive_seconds if (self.media_type or "").startswith("text/event-stream") else None

    async def stream_response(self, send: Send) -> None:
        interval = self.keep_alive_seconds
        if not interval:
            await super().stream_response(send)
            return

        # The iterator stays in this task, so what it cleans up and when is unchanged; a second task only
        # writes the comment line, and the lock keeps a frame whole.
        lock = asyncio.Lock()
        last_sent = time.monotonic()
        ticker: asyncio.Task[None] | None = None

        async def keep_alive() -> None:
            nonlocal last_sent
            # A failed send is the stream's to report, on its own next frame.
            with suppress(Exception):
                while True:
                    await asyncio.sleep(max(last_sent + interval - time.monotonic(), 0.0))
                    async with lock:
                        if time.monotonic() - last_sent < interval:
                            continue
                        await send({"type": "http.response.body", "body": KEEP_ALIVE_FRAME, "more_body": True})
                        last_sent = time.monotonic()

        async def tracked_send(message: Message) -> None:
            nonlocal last_sent, ticker
            async with lock:
                if ticker is not None and message["type"] == "http.response.body" and not message.get("more_body", False):
                    # Nothing may follow the frame that ends the body.
                    ticker.cancel()
                    ticker = None
                await send(message)
                last_sent = time.monotonic()
            if message["type"] == "http.response.start":
                ticker = asyncio.create_task(keep_alive())

        try:
            await super().stream_response(tracked_send)
        finally:
            if ticker is not None:
                ticker.cancel()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A disconnect during send leaves an async generator suspended at
            # yield. Starlette does not close it; do so before DB dependencies
            # exit, including failures before the first body frame is sent.
            with CancelScope(shield=True):
                try:
                    close = getattr(self.body_iterator, "aclose", None)
                    if close is not None:
                        await close()
                finally:
                    if self.close_callback is not None:
                        await self.close_callback()


def sound_response(sound: Generator[bytes, None, None], *, headers: dict[str, str] | None = None) -> AgentStreamingResponse:
    """MP3 from a synchronous generator, taken on the threadpool.

    The generator is closed there as soon as the listener leaves. Left to the garbage collector, the session a model
    speaks in would stay open and paid for, and its closing would hold up whatever thread the collector runs on.
    """

    async def close() -> None:
        await run_in_threadpool(sound.close)

    return AgentStreamingResponse(iterate_in_threadpool(sound), close_callback=close, media_type="audio/mpeg", headers=headers)
