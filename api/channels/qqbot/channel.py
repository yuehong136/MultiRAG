"""QQ Bot gateway and text replies for a managed binding."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from api.channels.core.base import Channel, IncomingMessage, MessageAdmission, OutgoingMessage
from api.channels.managed import opaque_account
from api.channels.provider import ChannelWorkerError

LOGGER = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.sgroup.qq.com"
DEFAULT_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
DISPATCH_DRAIN_TIMEOUT = 4
RECONNECT_DELAY = 3
START_TIMEOUT = 30

_DESTINATION_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_MESSAGE_PATHS = {
    "c2c": "/v2/users/{peer_id}/messages",
    "group": "/v2/groups/{peer_id}/messages",
    "dm": "/dms/{peer_id}/messages",
    "channel": "/channels/{peer_id}/messages",
}


@dataclass(frozen=True, slots=True)
class QQBotAccount:
    account_id: str
    app_id: str
    client_secret: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL


def _msg_seq() -> int:
    return int((time.time() * 1000) % 65535) or random.randint(1, 65535)


def _normalize_target(chat_id: str) -> tuple[str, str]:
    kind, separator, peer_id = chat_id.strip().removeprefix("qqbot:").partition(":")
    return (kind, peer_id) if separator else ("c2c", kind)


def _incoming_chat_id(chat_type: str, peer_id: str) -> str:
    return f"qqbot:{chat_type}:{peer_id}"


async def _reject_gateway_redirect(session: aiohttp.ClientSession, context: Any, params: aiohttp.TraceRequestRedirectParams) -> None:
    raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")


class QQBotChannel(Channel):
    channel_id = "qqbot"

    def __init__(self, account: QQBotAccount) -> None:
        super().__init__()
        self.account = account
        self.account_id = account.account_id
        self._task: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._session_id: str | None = None
        self._seq: int | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._heartbeat_acknowledged = True
        self._gateway_authenticated = False
        self._dispatch_tasks: set[asyncio.Task[MessageAdmission]] = set()
        self._stopping = False

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done() and not self._stopping

    async def start(self) -> None:
        if self.is_running:
            return
        self._stopping = False
        self._ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._run(), name="qqbot-gateway")
        try:
            await asyncio.wait_for(self._ready, timeout=START_TIMEOUT)
        except (Exception, asyncio.CancelledError):
            await self.stop()
            raise

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._ready is not None:
            self._ready.cancel()
            self._ready = None

        # Keep dispatches on the binding worker's loop so pending admissions
        # and replies can complete even after the gateway socket has closed.
        draining = set(self._dispatch_tasks)
        if draining:
            _, pending = await asyncio.wait(draining, timeout=DISPATCH_DRAIN_TIMEOUT)
            for task in pending:
                task.cancel()
            await asyncio.gather(*draining, return_exceptions=True)
        self._dispatch_tasks.clear()
        self._session_id = None
        self._seq = None

    async def send(self, message: OutgoingMessage) -> None:
        chat_type, peer_id = _normalize_target(message.chat_id)
        path = _MESSAGE_PATHS.get(chat_type)
        if path is None or not _DESTINATION_ID.fullmatch(peer_id):
            raise ChannelWorkerError("CHANNEL_PROVIDER_DESTINATION_INVALID")
        token = await self._get_access_token()
        body: dict[str, Any] = {"content": message.text, "msg_type": 0, "msg_seq": _msg_seq()}
        if message.reply_to_message_id:
            body["msg_id"] = message.reply_to_message_id
        response = await self._request_json(token, "POST", path.format(peer_id=peer_id), body)
        if not isinstance(response.get("id"), str) or not response["id"]:
            raise ChannelWorkerError("CHANNEL_PROVIDER_SEND_REJECTED")

    async def _run(self) -> None:
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(_reject_gateway_redirect)
        timeout = aiohttp.ClientTimeout(total=35, connect=5)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False, trace_configs=[trace]) as session:
            while not self._stopping:
                try:
                    token = await self._get_access_token()
                    gateway_url = await self._get_gateway_url(token)
                    async with session.ws_connect(
                        gateway_url,
                        heartbeat=None,
                        timeout=aiohttp.ClientWSTimeout(ws_close=1),
                    ) as ws:
                        await self._run_ws_session(ws, token)
                except (aiohttp.ClientError, ChannelWorkerError, TimeoutError):
                    if self._ready is not None and not self._ready.done():
                        self._ready.set_exception(ChannelWorkerError("CHANNEL_PROVIDER_START_FAILED"))
                        return
                    LOGGER.warning("channel_event=qqbot_gateway_failed error_code=CHANNEL_PROVIDER_CONNECTION_FAILED")
                if not self._stopping:
                    await asyncio.sleep(RECONNECT_DELAY)

    async def _run_ws_session(self, ws: aiohttp.ClientWebSocketResponse, token: str) -> None:
        self._gateway_authenticated = False
        try:
            # A socket that never sends HELLO or confirms authentication must
            # not leave a previously connected worker hanging after reconnect.
            async with asyncio.timeout(START_TIMEOUT) as handshake:
                async for msg in ws:
                    if self._stopping:
                        break
                    if msg.type is aiohttp.WSMsgType.TEXT:
                        await self._handle_ws_payload(ws, msg.data, token)
                    elif msg.type is aiohttp.WSMsgType.BINARY:
                        await self._handle_ws_payload(ws, msg.data.decode("utf-8", "replace"), token)
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break
                    if self._gateway_authenticated and handshake.when() is not None:
                        handshake.reschedule(None)
        finally:
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                await asyncio.gather(self._heartbeat_task, return_exceptions=True)
                self._heartbeat_task = None

    async def _handle_ws_payload(self, ws: aiohttp.ClientWebSocketResponse, payload: str, token: str) -> None:
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return

        op = obj.get("op")
        data = obj.get("d")
        if op == 10:
            interval = data.get("heartbeat_interval") if isinstance(data, dict) else None
            if type(interval) is not int or interval <= 0 or self._heartbeat_task is not None:
                raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
            await self._send_identify_or_resume(ws, token)
            self._heartbeat_acknowledged = True
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws, interval), name="qqbot-heartbeat")
            return

        if op == 11:
            self._heartbeat_acknowledged = True
        elif op == 1 and self._heartbeat_task is not None:
            self._heartbeat_acknowledged = False
            await ws.send_json({"op": 1, "d": self._seq})
        elif op in (7, 9):
            if op == 9 and data is not True:
                self._session_id = None
                self._seq = None
            await ws.close()
        elif op == 0 and self._heartbeat_task is not None:
            event_type = obj.get("t")
            seq = obj.get("s")
            if type(seq) is int:
                self._seq = seq
            if event_type == "READY":
                session_id = data.get("session_id") if isinstance(data, dict) else None
                if not isinstance(session_id, str) or not session_id:
                    raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
                self._session_id = session_id
                self._gateway_authenticated = True
                if self._ready is not None and not self._ready.done():
                    self._ready.set_result(None)
                return
            if event_type == "RESUMED":
                self._gateway_authenticated = self._session_id is not None
                return
            if self._session_id is None or not isinstance(event_type, str):
                return
            incoming = self._normalize_incoming_event(event_type, data)
            if incoming is not None:
                task = asyncio.create_task(self._dispatch(incoming), name="qqbot-dispatch")
                self._dispatch_tasks.add(task)
                task.add_done_callback(self._dispatch_tasks.discard)

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse, interval_ms: int) -> None:
        delay = max(interval_ms / 1000.0, 1.0)
        try:
            while not ws.closed:
                await asyncio.sleep(delay)
                if not self._heartbeat_acknowledged:
                    await ws.close()
                    return
                self._heartbeat_acknowledged = False
                await ws.send_json({"op": 1, "d": self._seq})
        except (aiohttp.ClientError, ConnectionError, TimeoutError):
            LOGGER.warning("channel_event=qqbot_heartbeat_failed error_code=CHANNEL_PROVIDER_CONNECTION_FAILED")
            await ws.close()

    async def _send_identify_or_resume(self, ws: aiohttp.ClientWebSocketResponse, token: str) -> None:
        auth = f"QQBot {token}"
        if self._session_id and self._seq is not None:
            await ws.send_json({"op": 6, "d": {"token": auth, "session_id": self._session_id, "seq": self._seq}})
            return
        # QQ channel mentions, guild direct messages, QQ groups and QQ C2C.
        await ws.send_json({"op": 2, "d": {"token": auth, "intents": (1 << 30) | (1 << 12) | (1 << 25), "shard": [0, 1]}})

    def _normalize_incoming_event(self, event_type: str, data: Any) -> IncomingMessage | None:
        if not isinstance(data, dict) or not isinstance(data.get("author"), dict):
            return None
        author = data["author"]
        if event_type == "C2C_MESSAGE_CREATE":
            sender = author.get("user_openid")
            kind, peer, chat_type = "c2c", sender, "p2p"
        elif event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            sender = author.get("member_openid")
            kind, peer, chat_type = "group", data.get("group_openid"), "group"
        elif event_type == "DIRECT_MESSAGE_CREATE":
            sender = author.get("id")
            kind, peer, chat_type = "dm", data.get("guild_id"), "p2p"
        elif event_type == "AT_MESSAGE_CREATE":
            sender = author.get("id")
            kind, peer, chat_type = "channel", data.get("channel_id"), "channel"
        else:
            return None

        message_id = data.get("id")
        content = data.get("content")
        if not isinstance(peer, str) or not _DESTINATION_ID.fullmatch(peer) or not isinstance(sender, str) or not sender:
            return None
        if not isinstance(message_id, str) or not message_id or not isinstance(content, str) or not content.strip() or author.get("bot") is True:
            return None
        return IncomingMessage(
            channel=self.channel_id,
            account_id=self.account_id,
            chat_id=_incoming_chat_id(kind, peer),
            chat_type=chat_type,
            message_id=message_id,
            sender_id=sender,
            text=content,
            raw=data,
        )

    async def _get_access_token(self) -> str:
        data = await self._request_json(None, "POST", DEFAULT_TOKEN_URL, {"appId": self.account.app_id, "clientSecret": self.account.client_secret}, absolute_url=True)
        token = data.get("access_token") or data.get("accessToken")
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable() or any(ch.isspace() for ch in token):
            raise ChannelWorkerError("CHANNEL_PROVIDER_CREDENTIAL_REJECTED")
        return token

    async def _get_gateway_url(self, access_token: str) -> str:
        data = await self._request_json(access_token, "GET", "/gateway")
        url = data.get("url")
        if not isinstance(url, str) or not url:
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
        try:
            gateway = urlsplit(url)
            base = urlsplit(self.account.base_url)
            scheme = "wss" if base.scheme == "https" else "ws"
            if gateway.scheme != scheme or gateway.hostname != base.hostname or gateway.port != base.port or gateway.username is not None or gateway.password is not None or gateway.fragment:
                raise ValueError
        except ValueError:
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID") from None
        return url

    async def _request_json(
        self,
        access_token: str | None,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        absolute_url: bool = False,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"QQBot {access_token}"} if access_token is not None else {}
        url = path if absolute_url else f"{self.account.base_url.rstrip('/')}{path}"
        timeout = aiohttp.ClientTimeout(total=35, connect=5)
        try:
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
                async with session.request(method, url, headers=headers, json=body, allow_redirects=False) as response:
                    if not 200 <= response.status < 300:
                        raise ChannelWorkerError("CHANNEL_PROVIDER_HTTP_REJECTED")
                    data = await response.json(content_type=None)
                    if not isinstance(data, dict):
                        raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
                    return data
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise ChannelWorkerError("CHANNEL_PROVIDER_TRANSPORT_FAILED") from None


def _build(cfg: dict[str, str]) -> Channel:
    return QQBotChannel(QQBotAccount(account_id=opaque_account(cfg["app_id"]), app_id=cfg["app_id"], client_secret=cfg["client_secret"]))
