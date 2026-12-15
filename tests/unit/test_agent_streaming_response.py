"""ASGI response-owned close, distinct from TCP integration acceptance."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from starlette.requests import ClientDisconnect

from api.utils.agent_completion import parse_agent_completion_chunk
from api.utils.agent_streaming import KEEP_ALIVE_FRAME, AgentStreamingResponse


@pytest.mark.parametrize("spec,at_start", [("2.3", False), ("2.4", False), ("2.4", True)])
async def test_response_closes_owned_iterator_before_dependencies_exit(spec: str, at_start: bool) -> None:
    closed: list[str] = []
    sending = asyncio.Event()
    never = asyncio.Event()

    async def source() -> AsyncGenerator[str, None]:
        try:
            yield "prefetched"
            yield "message"
            pytest.fail("response resumed a disconnected source")
        finally:
            closed.append("source")

    answers = source()
    assert await anext(answers) == "prefetched"

    async def body() -> AsyncGenerator[str, None]:
        async for answer in answers:
            yield answer

    async def callback() -> None:
        await answers.aclose()
        closed.append("callback")

    response = AgentStreamingResponse(body(), close_callback=callback)

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == ("http.response.start" if at_start else "http.response.body"):
            sending.set()
            if spec == "2.4":
                raise OSError("actual ASGI send failure")
            await never.wait()

    async def receive() -> dict[str, Any]:
        await sending.wait()
        return {"type": "http.disconnect"}

    scope = {"type": "http", "asgi": {"spec_version": spec}}
    if spec == "2.4":
        with pytest.raises(ClientDisconnect):
            await response(scope, receive, send)
    else:
        await response(scope, receive, send)
    assert closed == ["source", "callback"]


async def test_response_propagates_task_cancellation_after_closing() -> None:
    closed: list[bool] = []
    entered = asyncio.Event()

    async def source() -> AsyncGenerator[str, None]:
        try:
            yield "message"
        finally:
            closed.append(True)

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            entered.set()
            await asyncio.Event().wait()

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    response = AgentStreamingResponse(source())
    task = asyncio.create_task(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True]


async def _body_frames(response: AgentStreamingResponse) -> list[bytes]:
    frames: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            frames.append(message["body"])

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    return frames


async def test_event_stream_sends_comment_lines_only_while_it_is_silent() -> None:
    async def source() -> AsyncGenerator[str, None]:
        yield "data:first\n\n"
        await asyncio.sleep(0.2)
        yield "data:second\n\n"

    frames = await _body_frames(AgentStreamingResponse(source(), media_type="text/event-stream", keep_alive_seconds=0.05))

    assert frames[0] == b"data:first\n\n"
    assert frames[-2:] == [b"data:second\n\n", b""]
    silent = frames[1:-2]
    # 0.2 s of silence at one line per 0.05 s; timers may run late, never early.
    assert 1 <= len(silent) <= 4
    assert set(silent) == {KEEP_ALIVE_FRAME}
    # The line is an SSE comment: the stream's own parser reads no event from it.
    assert parse_agent_completion_chunk(KEEP_ALIVE_FRAME.decode()) == []


async def test_keep_alive_stops_with_the_stream_and_leaves_other_bodies_alone() -> None:
    async def source() -> AsyncGenerator[str, None]:
        yield "data:only\n\n"

    before = asyncio.all_tasks()
    assert await _body_frames(AgentStreamingResponse(source(), media_type="text/event-stream", keep_alive_seconds=0.01)) == [b"data:only\n\n", b""]
    await asyncio.sleep(0.05)
    assert asyncio.all_tasks() == before

    async def slow_json() -> AsyncGenerator[str, None]:
        await asyncio.sleep(0.05)
        yield "{}"

    assert await _body_frames(AgentStreamingResponse(slow_json(), media_type="application/json", keep_alive_seconds=0.01)) == [b"{}", b""]


async def test_keep_alive_ends_when_the_client_is_gone() -> None:
    sent: list[bytes] = []

    async def source() -> AsyncGenerator[str, None]:
        yield "data:first\n\n"
        await asyncio.Event().wait()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            sent.append(message["body"])
            if message["body"] == KEEP_ALIVE_FRAME:
                raise OSError("client is gone")

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    response = AgentStreamingResponse(source(), media_type="text/event-stream", keep_alive_seconds=0.01)
    before = asyncio.all_tasks()
    task = asyncio.create_task(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    await asyncio.sleep(0.08)
    # One failed line, then no more: the stream itself reports a lost client on its next frame.
    assert sent == [b"data:first\n\n", KEEP_ALIVE_FRAME]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert asyncio.all_tasks() == before
