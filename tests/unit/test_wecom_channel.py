"""Exercise smart-bot authentication, messages and lifecycle on a loopback socket."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from api.channel_runtime.schemas import RuntimeCredential
from api.channels.core.base import IncomingMessage, OutgoingMessage
from api.channels.provider import ChannelWorkerError, worker_provider
from api.channels.wecom import channel as wecom


@pytest.fixture
async def gateway(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[[Callable[[web.Request], Awaitable[web.WebSocketResponse]]], Awaitable[None]]]:
    app = web.Application()
    runner = web.AppRunner(app, shutdown_timeout=1)

    async def listen(handler: Callable[[web.Request], Awaitable[web.WebSocketResponse]]) -> None:
        app.router.add_get("/", handler)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        monkeypatch.setattr(wecom, "WECOM_WS_URL", f"ws://127.0.0.1:{runner.addresses[0][1]}")
        monkeypatch.setattr(wecom, "HEARTBEAT_INTERVAL", 0.15)
        monkeypatch.setattr(wecom, "RECONNECT_DELAY", 0.01)

    try:
        yield listen
    finally:
        await runner.cleanup()


def bot() -> wecom.WeComChannel:
    fields = {"connection_type": "websocket", "bot_id": "bot", "secret": "fixture"}
    plan = worker_provider("wecom").build_managed(credential=RuntimeCredential(fields=fields), public_config={"credential": {"connection_type": "websocket", "bot_id": "bot"}})
    assert isinstance(plan.channel, wecom.WeComChannel)
    return plan.channel


Gateway = Callable[[Callable[[web.Request], Awaitable[web.WebSocketResponse]]], Awaitable[None]]


async def test_gateway_subscribe_heartbeat_reconnect_events_and_reply(gateway: Gateway) -> None:
    channel = bot()
    incoming: asyncio.Queue[IncomingMessage] = asyncio.Queue()
    sockets: asyncio.Queue[web.WebSocketResponse] = asyncio.Queue()
    frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    pings: asyncio.Queue[None] = asyncio.Queue()
    subscriptions: list[dict[str, Any]] = []

    async def socket(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(autoping=False)
        await ws.prepare(request)
        subscription = await ws.receive_json()
        subscriptions.append(subscription)
        await ws.send_json({"headers": subscription["headers"], "errcode": 0})
        sockets.put_nowait(ws)
        async for frame in ws:
            if frame.type == aiohttp.WSMsgType.PING:
                pings.put_nowait(None)
                await ws.pong(frame.data)
            elif frame.type == aiohttp.WSMsgType.TEXT:
                data = frame.json()
                frames.put_nowait(data)
                await ws.send_json({"cmd": "aibot_send_msg", "headers": data["headers"], "errcode": 1 if data["body"]["chatid"] == "bad" else 0})
        return ws

    await gateway(socket)
    channel.set_message_handler(incoming.put)
    try:
        async with asyncio.timeout(5):
            await channel.start()
            first = await sockets.get()
            await pings.get()
            await first.close()
            second = await sockets.get()
            assert len(subscriptions) == 2
            for sub in subscriptions:
                assert sub["cmd"] == "aibot_subscribe" and sub["body"] == {"bot_id": "bot", "secret": "fixture"}
            assert subscriptions[0]["headers"]["req_id"] != subscriptions[1]["headers"]["req_id"]
            body = {"from": {"userid": "owner"}, "msgtype": "text", "msgid": "msg", "text": {"content": "hello"}}
            await second.send_str("invalid")
            await second.send_json({"cmd": "aibot_event_callback", "body": {"event": {"eventtype": "enter_chat"}}})
            await second.send_json({"cmd": "aibot_msg_callback", "body": {**body, "msgtype": "image"}})
            await second.send_bytes(json.dumps({"cmd": "aibot_msg_callback", "body": body}).encode())
            await second.send_json({"cmd": "aibot_msg_callback", "headers": {"req_id": "req"}, "body": {**body, "chattype": "group", "chatid": "group"}})
            direct, group = await incoming.get(), await incoming.get()
            assert (direct.chat_id, direct.chat_type, direct.message_id, direct.text) == ("owner", "p2p", "msg", "hello")
            assert (group.chat_id, group.chat_type, group.message_id, group.sender_id) == ("group", "group", "req", "owner")
            await channel.send(OutgoingMessage("group", "answer"))
            frame = await frames.get()
            assert frame["cmd"] == "aibot_send_msg" and frame["body"] == {"chatid": "group", "msgtype": "markdown", "markdown": {"content": "answer"}}
            with pytest.raises(ChannelWorkerError, match="SEND_REJECTED"):
                await channel.send(OutgoingMessage("bad", "answer"))
            await second.send_json({"cmd": "aibot_event_callback", "body": {"event": {"eventtype": "disconnected_event"}}})
            assert channel._task is not None
            await channel._task
            assert not channel.is_running
            assert sockets.empty() and incoming.empty()
            with pytest.raises(ChannelWorkerError, match="STOPPED"):
                await channel.send(OutgoingMessage("owner", "answer"))
    finally:
        await channel.stop()
    assert not channel.is_running and channel._session is None


@pytest.mark.parametrize(("error", "wrong_id", "code"), [(853000, False, "CREDENTIAL_REJECTED"), (0, True, "START_FAILED")])
async def test_rejected_subscription_never_becomes_ready(gateway: Gateway, error: int, wrong_id: bool, code: str) -> None:
    calls = 0

    async def socket(request: web.Request) -> web.WebSocketResponse:
        nonlocal calls
        calls += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sub = await ws.receive_json()
        await ws.send_json({"headers": {"req_id": "wrong"} if wrong_id else sub["headers"], "errcode": error})
        await ws.close()
        return ws

    await gateway(socket)
    channel = bot()
    with pytest.raises(ChannelWorkerError, match=code):
        await channel.start()
    await channel.stop()
    assert not channel.is_running and calls == 1


async def test_stop_interrupts_subscription_before_ready(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> None:
    # Canvas can load nest_asyncio after the transport is imported. Its loop
    # then creates stdlib Python Futures in place of the native Future class.
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "create_future", lambda: asyncio.futures._PyFuture(loop=loop))
    subscribed = asyncio.Event()
    disconnected = asyncio.Event()

    async def socket(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        subscribed.set()
        await ws.receive()
        disconnected.set()
        return ws

    await gateway(socket)
    channel = bot()
    start = asyncio.create_task(channel.start())
    async with asyncio.timeout(2):
        await subscribed.wait()
        assert not channel.is_running
        await channel.stop()
        with pytest.raises(asyncio.CancelledError):
            await start
        await disconnected.wait()
    assert channel._session is None and not channel.is_running
