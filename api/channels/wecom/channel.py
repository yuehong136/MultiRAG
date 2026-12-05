"""WeCom encrypted callback and smart-bot WebSocket transports."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from uuid import uuid4

import aiohttp

from api.channel_runtime.schemas import WECOM_WS_CREDENTIAL_REJECTED, WECOM_WS_DISPLACED
from api.channels.callback import CallbackChannel
from api.channels.core.base import IncomingMessage, MessageAdmission, OutgoingMessage
from api.channels.provider import ChannelWorkerError

LOGGER = logging.getLogger(__name__)
WECOM_WS_URL = "wss://openws.work.weixin.qq.com"
RECONNECT_DELAY = 3
HEARTBEAT_INTERVAL = 25
ACK_TIMEOUT = 10


async def _reject_redirect(session: aiohttp.ClientSession, context: Any, params: aiohttp.TraceRequestRedirectParams) -> None:
    raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")


class WeComChannel(CallbackChannel):
    channel_id = "wecom"

    def __init__(self, credential: dict[str, str]) -> None:
        self.connection_type = credential.get("connection_type", "webhook")
        self.retryable_ingress = self.connection_type == "webhook"
        identity = credential["bot_id"] if self.connection_type == "websocket" else credential["corp_id"] + ":" + credential["agent_id"]
        super().__init__(credential, identity)
        self.terminal_error: str | None = None
        self.connection_changed = asyncio.Event()
        self._ready: asyncio.Future[None] | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._pending: dict[str, asyncio.Future[bool]] = {}
        self._dispatches: set[asyncio.Task[MessageAdmission]] = set()
        self._token = ""
        self._expires = 0.0
        self._token_lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        if self.connection_type == "webhook":
            return super().is_running
        return super().is_running and self._ready is not None and self._ready.done() and not self._ready.cancelled() and self._ready.exception() is None

    @property
    def is_connected(self) -> bool:
        return self.is_running if self.connection_type == "webhook" else self._ws is not None and not self._ws.closed

    async def start(self) -> None:
        if self.connection_type == "webhook":
            await super().start()
            return
        if self._task is not None and not self._task.done() and self._ready is not None:
            await asyncio.shield(self._ready)
            return
        await self.stop()
        self.terminal_error = None
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(_reject_redirect)
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35, connect=5), trust_env=False, trace_configs=[trace])
        ready = self._ready = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._run_websocket(), name="wecom-websocket")
        try:
            await asyncio.wait_for(ready, timeout=30)
        except (Exception, asyncio.CancelledError):
            await self.stop()
            raise

    async def stop(self) -> None:
        if self._ready is not None:
            self._ready.cancel()
            self._ready = None
        await super().stop()
        for task in self._dispatches:
            task.cancel()
        await asyncio.gather(*self._dispatches, return_exceptions=True)
        self._dispatches.clear()

    async def _run_websocket(self) -> None:
        ready = self._ready
        assert self._session is not None and ready is not None
        while True:
            try:
                async with self._session.ws_connect(WECOM_WS_URL, heartbeat=HEARTBEAT_INTERVAL, timeout=aiohttp.ClientWSTimeout(ws_close=1)) as ws:
                    await self._subscribe_websocket(ws)
                    self._ws = ws
                    self.connection_changed.set()
                    if not ready.done():
                        ready.set_result(None)
                    async for msg in ws:
                        if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                            if not self._handle_ws_payload(msg.data):
                                self.terminal_error = WECOM_WS_DISPLACED
                                return
            except (aiohttp.ClientError, TimeoutError, ValueError, ChannelWorkerError) as error:
                rejected = isinstance(error, ChannelWorkerError) and str(error) == WECOM_WS_CREDENTIAL_REJECTED
                if rejected:
                    self.terminal_error = WECOM_WS_CREDENTIAL_REJECTED
                if not ready.done():
                    code = self.terminal_error or "CHANNEL_PROVIDER_START_FAILED"
                    ready.set_exception(ChannelWorkerError(code))
                    return
                if rejected:
                    return
                LOGGER.warning("channel_event=wecom_ws_reconnect error_code=CHANNEL_PROVIDER_CONNECTION_FAILED")
            finally:
                self._ws = None
                self.connection_changed.set()
                for ack in self._pending.values():
                    if not ack.done():
                        ack.set_result(False)
            await asyncio.sleep(RECONNECT_DELAY)

    async def _subscribe_websocket(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        request_id = uuid4().hex
        await ws.send_json({"cmd": "aibot_subscribe", "headers": {"req_id": request_id}, "body": {"bot_id": self.credential["bot_id"], "secret": self.credential["secret"]}})
        frame = await asyncio.wait_for(ws.receive(), timeout=ACK_TIMEOUT)
        if frame.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
        ack = json.loads(frame.data)
        if not isinstance(ack, dict) or not isinstance(ack.get("headers"), dict) or ack["headers"].get("req_id") != request_id or ack.get("cmd") not in (None, "aibot_subscribe"):
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
        if ack.get("errcode") in (853000, "853000"):
            raise ChannelWorkerError(WECOM_WS_CREDENTIAL_REJECTED)
        if str(ack.get("errcode")) != "0":
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")

    def _handle_ws_payload(self, payload: str | bytes) -> bool:
        try:
            obj = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            return True
        if not isinstance(obj, dict):
            return True
        cmd = obj.get("cmd")
        body, headers = obj.get("body"), obj.get("headers")
        req_id = headers.get("req_id") if isinstance(headers, dict) else None
        if cmd in (None, "aibot_send_msg") and isinstance(req_id, str):
            ack = self._pending.get(req_id)
            if ack is not None and not ack.done():
                ack.set_result(str(obj.get("errcode")) == "0")
        if not isinstance(body, dict):
            return True
        if cmd == "aibot_event_callback":
            event = body.get("event")
            return not (isinstance(event, dict) and event.get("eventtype") == "disconnected_event")
        if cmd == "aibot_msg_callback" and body.get("msgtype") == "text":
            self._handle_ws_message(req_id, body)
        return True

    def _handle_ws_message(self, req_id: Any, body: dict[str, Any]) -> None:
        sender, text = body.get("from"), body.get("text")
        sender_id = sender.get("userid") if isinstance(sender, dict) else None
        content = text.get("content") if isinstance(text, dict) else None
        msg_id = req_id or body.get("msgid")
        if not all(isinstance(value, str) and value.strip() for value in (sender_id, content, msg_id)):
            return
        chat_type = "group" if body.get("chattype") == "group" else "p2p"
        chat_id = body.get("chatid") or (sender_id if chat_type == "p2p" else None)
        if not isinstance(chat_id, str) or not chat_id.strip():
            return
        message = IncomingMessage(channel=self.channel_id, account_id=self.account_id, chat_id=chat_id, chat_type=chat_type, message_id=msg_id, sender_id=sender_id, sender_type="user", text=content)
        # Reading must continue while a handler waits for a send acknowledgement.
        if len(self._dispatches) >= 256:
            LOGGER.warning("channel_event=wecom_admission_full result=dropped")
            return
        task = asyncio.create_task(self._dispatch(message))
        self._dispatches.add(task)
        task.add_done_callback(self._dispatches.discard)

    async def _send_websocket_message(self, message: OutgoingMessage) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            raise ChannelWorkerError("CHANNEL_TRANSPORT_STOPPED")
        if not message.text.strip():
            raise ChannelWorkerError("CHANNEL_PROVIDER_SEND_REJECTED")
        request_id = uuid4().hex
        ack = asyncio.get_running_loop().create_future()
        self._pending[request_id] = ack
        try:
            async with asyncio.timeout(ACK_TIMEOUT):
                await ws.send_json({"cmd": "aibot_send_msg", "headers": {"req_id": request_id}, "body": {"chatid": message.chat_id, "msgtype": "markdown", "markdown": {"content": message.text}}})
                if not await ack:
                    raise ChannelWorkerError("CHANNEL_PROVIDER_SEND_REJECTED")
        except (aiohttp.ClientError, OSError, TimeoutError):
            raise ChannelWorkerError("CHANNEL_PROVIDER_TRANSPORT_FAILED") from None
        finally:
            self._pending.pop(request_id, None)

    async def _access_token(self) -> str:
        async with self._token_lock:
            if self._token and time.monotonic() < self._expires:
                return self._token
            data = await self.request("GET", "https://qyapi.weixin.qq.com/cgi-bin/gettoken", params={"corpid": self.credential["corp_id"], "corpsecret": self.credential["corp_secret"]})
            if data.get("errcode") != 0 or not isinstance(data.get("access_token"), str):
                raise ChannelWorkerError("CHANNEL_PROVIDER_CREDENTIAL_REJECTED")
            self._token = data["access_token"]
            self._expires = time.monotonic() + max(0, int(data.get("expires_in", 7200)) - 60)
            return self._token

    async def send(self, message: OutgoingMessage) -> None:
        if "|" in message.chat_id or message.chat_id.casefold() == "@all" or not message.chat_id or message.chat_id != message.chat_id.strip():
            raise ChannelWorkerError("CHANNEL_PROVIDER_DESTINATION_INVALID")
        if self.connection_type == "websocket":
            await self._send_websocket_message(message)
            return
        # WeCom limits text to 2048 UTF-8 bytes, rather than Python characters.
        chunks: list[str] = []
        chunk = ""
        for character in message.text:
            if len((chunk + character).encode()) > 2000:
                chunks.append(chunk)
                chunk = ""
            chunk += character
        if chunk:
            chunks.append(chunk)
        for text in chunks:
            token = await self._access_token()
            data = await self.request(
                "POST",
                "https://qyapi.weixin.qq.com/cgi-bin/message/send",
                params={"access_token": token},
                json={"touser": message.chat_id, "msgtype": "text", "agentid": int(self.credential["agent_id"]), "text": {"content": text}, "safe": 0},
            )
            if data.get("errcode") != 0 or data.get("invaliduser") or data.get("unlicenseduser"):
                if data.get("errcode") in {40014, 42001}:
                    self._token, self._expires = "", 0.0
                raise ChannelWorkerError("CHANNEL_PROVIDER_SEND_REJECTED")
