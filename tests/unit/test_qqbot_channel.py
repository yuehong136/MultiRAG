"""Exercise QQ Bot's wire protocol against an owned loopback gateway."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from unittest.mock import Mock

import pytest
from aiohttp import ClientWebSocketResponse, web

from api.channels.core.base import IncomingMessage, OutgoingMessage
from api.channels.provider import ChannelWorkerError
from api.channels.qqbot import channel as qqbot


@pytest.fixture
async def gateway() -> AsyncIterator[tuple[web.Application, Callable[[], Awaitable[str]]]]:
    app = web.Application()
    runner = web.AppRunner(app, shutdown_timeout=1)

    async def listen() -> str:
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    try:
        yield app, listen
    finally:
        await runner.cleanup()


async def test_gateway_reconnect_normalize_and_reply(gateway: tuple[web.Application, Callable[[], Awaitable[str]]], monkeypatch: pytest.MonkeyPatch) -> None:
    app, listen = gateway
    monkeypatch.setattr(qqbot, "RECONNECT_DELAY", 0)
    sent: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
    auth: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    received: asyncio.Queue[IncomingMessage] = asyncio.Queue()
    heartbeats: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    close_third = asyncio.Event()
    calls = 0
    token_requests: list[dict[str, str]] = []

    async def token(request: web.Request) -> web.Response:
        assert "Authorization" not in request.headers
        token_requests.append(await request.json())
        return web.json_response({"access_token": "access-test"})

    async def discovery(request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == "QQBot access-test"
        return web.json_response({"url": f"ws://{request.host}/gateway-socket"})

    async def send(request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == "QQBot access-test"
        if request.path == "/v2/users/rejected/messages":
            return web.json_response({"code": 101}, status=200)
        sent.put_nowait((request.path, await request.json()))
        return web.json_response({"id": "sent"})

    async def socket(request: web.Request) -> web.WebSocketResponse:
        nonlocal calls
        calls += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 1000}})
        auth.put_nowait(await ws.receive_json())
        if calls == 1:
            await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "session-1"}})
            events = [
                ("C2C_MESSAGE_CREATE", {"author": {"user_openid": "c2c-user"}}),
                ("GROUP_AT_MESSAGE_CREATE", {"author": {"member_openid": "group-user"}, "group_openid": "group-id"}),
                ("DIRECT_MESSAGE_CREATE", {"author": {"id": "dm-user"}, "guild_id": "dm-id"}),
                ("AT_MESSAGE_CREATE", {"author": {"id": "channel-user"}, "channel_id": "channel-id"}),
            ]
            for seq, (kind, data) in enumerate(events, start=2):
                await ws.send_json({"op": 0, "s": seq, "t": kind, "d": {"id": f"event-{seq}", "content": "question", **data}})
            await ws.send_json({"op": 0, "s": 6, "t": "DIRECT_MESSAGE_CREATE", "d": {"id": "invalid", "content": "question", "author": {"id": "dm-user"}}})
            heartbeats.put_nowait(await ws.receive_json())
            await ws.send_json({"op": 11})
            await ws.send_json({"op": 7})
        elif calls == 2:
            await ws.send_json({"op": 0, "s": 7, "t": "RESUMED", "d": ""})
            await ws.send_json({"op": 9, "d": False})
        else:
            await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "session-2"}})
            await close_third.wait()
        await ws.close()
        return ws

    app.router.add_post("/token", token)
    app.router.add_get("/gateway", discovery)
    app.router.add_get("/gateway-socket", socket)
    app.router.add_post("/{destination:.+}/messages", send)
    base_url = await listen()
    monkeypatch.setattr(qqbot, "DEFAULT_TOKEN_URL", base_url + "/token")
    bot = qqbot.QQBotChannel(qqbot.QQBotAccount("account-hash", "12345", "secret-test", base_url))

    async def handle(message: IncomingMessage) -> None:
        received.put_nowait(message)

    bot.set_message_handler(handle)
    try:
        async with asyncio.timeout(8):
            await bot.start()
            assert bot.is_running
            expected_routes = [
                ("qqbot:c2c:c2c-user", "p2p", "c2c-user", "/v2/users/c2c-user/messages"),
                ("qqbot:group:group-id", "group", "group-user", "/v2/groups/group-id/messages"),
                ("qqbot:dm:dm-id", "p2p", "dm-user", "/dms/dm-id/messages"),
                ("qqbot:channel:channel-id", "channel", "channel-user", "/channels/channel-id/messages"),
            ]
            for seq, (recipient, kind, sender_id, path) in enumerate(expected_routes, start=2):
                message = await received.get()
                assert (message.chat_id, message.chat_type, message.sender_id, message.message_id) == (recipient, kind, sender_id, f"event-{seq}")
                assert message.account_id == "account-hash" and message.text == "question"
                await bot.send(OutgoingMessage(recipient, "answer", message.message_id))
                actual_path, body = await sent.get()
                assert actual_path == path
                assert body == {"content": "answer", "msg_id": f"event-{seq}", "msg_type": 0, "msg_seq": body["msg_seq"]}
                assert 1 <= body["msg_seq"] <= 65535
            assert received.empty()
            assert await heartbeats.get() == {"op": 1, "d": 6}
            identify = {"op": 2, "d": {"token": "QQBot access-test", "intents": (1 << 30) | (1 << 12) | (1 << 25), "shard": [0, 1]}}
            assert await auth.get() == identify
            assert await auth.get() == {"op": 6, "d": {"token": "QQBot access-test", "session_id": "session-1", "seq": 6}}
            assert await auth.get() == identify
            with pytest.raises(ChannelWorkerError, match="CHANNEL_PROVIDER_SEND_REJECTED"):
                await bot.send(OutgoingMessage("qqbot:c2c:rejected", "answer"))
            assert token_requests == [{"appId": "12345", "clientSecret": "secret-test"}] * 8
    finally:
        close_third.set()
        await bot.stop()
    assert not bot.is_running
    assert bot._heartbeat_task is None


async def test_start_rejects_untrusted_gateway_and_send_rejects_bad_path(gateway: tuple[web.Application, Callable[[], Awaitable[str]]], monkeypatch: pytest.MonkeyPatch) -> None:
    app, listen = gateway

    async def token(_: web.Request) -> web.Response:
        return web.json_response({"accessToken": "access-test"})

    async def untrusted_gateway(_: web.Request) -> web.Response:
        return web.json_response({"url": "ws://localhost:1/should-not-be-contacted"})

    app.router.add_post("/token", token)
    app.router.add_get("/gateway", untrusted_gateway)
    base_url = await listen()
    monkeypatch.setattr(qqbot, "DEFAULT_TOKEN_URL", base_url + "/token")
    bot = qqbot.QQBotChannel(qqbot.QQBotAccount("account-hash", "12345", "secret-test", base_url))

    with pytest.raises(ChannelWorkerError, match="CHANNEL_PROVIDER_START_FAILED"):
        await bot.start()
    assert not bot.is_running and bot._task is None
    with pytest.raises(ChannelWorkerError, match="CHANNEL_PROVIDER_DESTINATION_INVALID"):
        await bot.send(OutgoingMessage("qqbot:group:../token", "unused"))


async def test_stop_drains_then_cancels_in_flight_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = qqbot.QQBotChannel(qqbot.QQBotAccount("account-hash", "12345", "secret-test"))
    monkeypatch.setattr(qqbot, "DISPATCH_DRAIN_TIMEOUT", 0.1)
    entered: asyncio.Queue[str] = asyncio.Queue()
    release = asyncio.Event()
    completed, cancelled = asyncio.Event(), asyncio.Event()

    async def handle(message: IncomingMessage) -> None:
        entered.put_nowait(message.message_id)
        if message.message_id == "delivered":
            await release.wait()
            completed.set()
        else:
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    bot.set_message_handler(handle)

    ws = Mock(spec=ClientWebSocketResponse, closed=False)
    try:
        await bot._handle_ws_payload(ws, '{"op":10,"d":{"heartbeat_interval":1000}}', "test")
        await bot._handle_ws_payload(ws, '{"op":0,"s":1,"t":"READY","d":{"session_id":"test"}}', "test")
        for identifier in ("delivered", "blocked"):
            await bot._handle_ws_payload(
                ws,
                '{"op":0,"s":2,"t":"C2C_MESSAGE_CREATE","d":{"author":{"user_openid":"peer"},"id":"' + identifier + '","content":"question"}}',
                "test",
            )
        assert {await asyncio.wait_for(entered.get(), 1) for _ in range(2)} == {"delivered", "blocked"}
        assert len(bot._dispatch_tasks) == 2
        stop = asyncio.create_task(bot.stop())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(stop, 2)
        assert completed.is_set() and cancelled.is_set() and not bot._dispatch_tasks
    finally:
        if bot._heartbeat_task is not None:
            bot._heartbeat_task.cancel()
            await asyncio.gather(bot._heartbeat_task, return_exceptions=True)
