"""WhatsApp Web via the session-scoped gateway HTTP and event stream."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from api.channels.core.base import Channel, IncomingMessage, MessageAdmission, OutgoingMessage
from api.channels.provider import ChannelWorkerError

LOGGER = logging.getLogger(__name__)
WHATSAPP_DEFAULT_TIMEOUT_SECS = 30
WHATSAPP_GATEWAY_START_RETRY_SECS = 30
WHATSAPP_GATEWAY_RECONNECT_SECS = 3
_STATUSES = frozenset({"connecting", "qr", "expired", "connected", "disconnected", "error", "stopped"})
_PNG = "data:image/png;base64,"


@dataclass(frozen=True, slots=True)
class WhatsAppAccount:
    account_id: str = field(repr=False)
    gateway_base_url: str
    gateway_token: str = field(repr=False)
    timeout_secs: int = WHATSAPP_DEFAULT_TIMEOUT_SECS


def _default_gateway_base_url() -> str:
    port = os.getenv("WHATSAPP_GATEWAY_PORT", "3005")
    origin = os.getenv("WHATSAPP_GATEWAY_BASE_URL", f"http://127.0.0.1:{port}").rstrip("/")
    parts = urlsplit(origin)
    if not parts.hostname or parts.username is not None or parts.path or parts.query or parts.fragment or parts.port == 0:
        raise ValueError("WHATSAPP_GATEWAY_ORIGIN_INVALID")
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"}):
        raise ValueError("WHATSAPP_GATEWAY_ORIGIN_INVALID")
    return origin


def _build(account_id: str, cfg: dict[str, str]) -> WhatsAppChannel:
    token = cfg.get("gateway_token", "")
    if not re.fullmatch("[0-9a-f]{64}", account_id) or not re.fullmatch("[0-9a-f]{64}", token):
        raise ChannelWorkerError("CHANNEL_RUNTIME_CONFIG_INVALID")
    return WhatsAppChannel(WhatsAppAccount(account_id, _default_gateway_base_url(), token))


async def get_runtime_snapshot(credentials: dict[str, str]) -> dict[str, Any]:
    """Read live status directly across processes. Never persist the pairing image."""
    client = _build(credentials["session_key"], credentials)
    try:
        async with asyncio.timeout(3):
            result = await client._request_json("GET", "status")
        if result is None:
            return {"status": "waiting"}
        if not isinstance(result, dict):
            raise ValueError("Invalid gateway snapshot")
        client._apply_snapshot(result)
        return client.get_status_snapshot(result)
    finally:
        if client._http_session is not None:
            await client._http_session.close()


class WhatsAppChannel(Channel):
    channel_id = "whatsapp"
    retryable_ingress = True

    def __init__(self, account: WhatsAppAccount) -> None:
        super().__init__()
        self.account = account
        self.account_id = account.account_id
        self._task: asyncio.Task[None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._http_session: aiohttp.ClientSession | None = None
        self._status = "stopped"
        self._event_cursor = 0
        self.connection_changed = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def is_connected(self) -> bool:
        return self.is_running and self._status == "connected"

    def _gateway_url(self, path: str) -> str:
        return f"{self.account.gateway_base_url}/whatsapp/{self.account_id}/{path}"

    def _events_ws_url(self) -> str:
        return self._gateway_url(f"events/ws?after={self._event_cursor}").replace("http", "ws", 1)

    def _gateway_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.account.gateway_token}"}

    async def _ensure_http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.account.timeout_secs, connect=5), trust_env=False)
        return self._http_session

    async def _request_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        session = await self._ensure_http_session()
        async with session.request(method, self._gateway_url(path), json=payload, headers=self._gateway_headers(), allow_redirects=False) as response:
            if path == "status" and response.status == 404:
                return None
            if response.status != 200 or response.content_type != "application/json":
                raise ChannelWorkerError("CHANNEL_PROVIDER_HTTP_REJECTED")
            body = await response.json()
            if not isinstance(body, dict) or type(body.get("code")) is not int or body["code"] != 0 or "data" not in body:
                raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
            return body["data"]

    async def _request_json_with_retry(self) -> dict[str, Any]:
        deadline = time.monotonic() + WHATSAPP_GATEWAY_START_RETRY_SECS
        while True:
            try:
                snapshot = await self._request_json("POST", "start", {})
                if not isinstance(snapshot, dict):
                    raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
                return snapshot
            except (aiohttp.ClientError, TimeoutError, OSError):
                if time.monotonic() >= deadline:
                    raise ChannelWorkerError("CHANNEL_PROVIDER_TRANSPORT_FAILED") from None
                await asyncio.sleep(0.5)

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self.is_running:
                return
            self._status = "connecting"
            self._task = asyncio.create_task(self._run(), name="whatsapp-stream")
            self.connection_changed.set()

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            task, self._task = self._task, None
            if task is None:
                return
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            try:
                async with asyncio.timeout(4):
                    if await self._request_json("POST", "stop", {}) is not True:
                        raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError, ChannelWorkerError):
                LOGGER.warning("channel_event=whatsapp_gateway_stop_failed result=failed")
            finally:
                if self._http_session is not None:
                    await self._http_session.close()
                    self._http_session = None
                self._status = "stopped"
                self._event_cursor = 0
                self.connection_changed.set()

    async def send(self, message: OutgoingMessage) -> None:
        if not self.is_connected or not message.chat_id or not message.text:
            raise ChannelWorkerError("CHANNEL_TRANSPORT_STOPPED")
        payload = {"chat_id": message.chat_id, "text": message.text}
        if message.reply_to_message_id:
            payload["reply_to_message_id"] = message.reply_to_message_id
        try:
            if await self._request_json("POST", "send", payload) is not True:
                raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
            raise ChannelWorkerError("CHANNEL_PROVIDER_TRANSPORT_FAILED") from None

    async def _run(self) -> None:
        while True:
            try:
                self._apply_snapshot(await self._request_json_with_retry())
                await self._run_events_ws()
            except (ChannelWorkerError, aiohttp.ClientError, TimeoutError, ValueError, OSError):
                LOGGER.warning("channel_event=whatsapp_reconnecting result=failed")
            self._status = "disconnected"
            self.connection_changed.set()
            await asyncio.sleep(WHATSAPP_GATEWAY_RECONNECT_SECS)

    def _apply_snapshot(self, snapshot: dict[str, Any]) -> None:
        status = snapshot.get("status")
        if snapshot.get("session_key") != self.account_id or not isinstance(status, str) or status not in _STATUSES:
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
        # A snapshot advertises the high watermark, including unprocessed
        # backlog. Only reset when the gateway has lost the previous cursor.
        seq = snapshot.get("event_cursor")
        if type(seq) is int and 0 <= seq < self._event_cursor:
            self._event_cursor = 0
        if self._status != status:
            self._status = status
            self.connection_changed.set()

    async def _run_events_ws(self) -> None:
        session = await self._ensure_http_session()
        async with session.ws_connect(self._events_ws_url(), headers=self._gateway_headers(), heartbeat=20, max_msg_size=512 * 1024) as ws:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._handle_ws_payload(msg.data)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    raise ChannelWorkerError("CHANNEL_PROVIDER_TRANSPORT_FAILED")

    async def _handle_ws_payload(self, payload: str) -> None:
        obj = json.loads(payload)
        if not isinstance(obj, dict) or not isinstance(obj.get("data"), dict):
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
        if obj.get("type") == "snapshot":
            self._apply_snapshot(obj["data"])
        elif obj.get("type") == "event":
            await self._handle_event_item(obj["data"])

    async def _handle_event_item(self, item: dict[str, Any]) -> None:
        seq = item.get("seq")
        if type(seq) is not int or seq <= self._event_cursor or item.get("kind") != "message":
            return
        if item.get("session_key", self.account_id) != self.account_id or item.get("chat_type") not in ("dm", "group"):
            return
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("message_id", "chat_id", "sender_id", "text")):
            return
        if self._status != "connected":
            raise ChannelWorkerError("CHANNEL_TRANSPORT_STOPPED")
        chat_id, message_id = item["chat_id"], item["message_id"]
        # Keep the original message id for quoting. Redis claims and execution
        # use an opaque id scoped to this generation and conversation.
        scope = json.dumps([self.account_id, chat_id, message_id], separators=(",", ":"))
        incoming = IncomingMessage(
            channel=self.channel_id,
            account_id=self.account_id,
            chat_id=chat_id,
            chat_type="p2p" if item["chat_type"] == "dm" else "group",
            message_id=message_id,
            # Gateway accepts only inbound user chats and group participants.
            # BindingBridge rejects an unspecified sender before queueing.
            sender_type="user",
            sender_id=item["sender_id"],
            text=item["text"],
            request_id=hashlib.sha256(scope.encode()).hexdigest(),
        )
        if await self._dispatch(incoming) == MessageAdmission.RETRY:
            # Reconnect without advancing the cursor when the queue is full.
            raise ChannelWorkerError("WHATSAPP_ADMISSION_RETRY")
        self._event_cursor = seq

    def get_status_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Project an allowlist for the dedicated, authorized pairing request."""
        if self._status != "qr":
            return {"status": "waiting" if self._status == "stopped" else self._status}
        issued, expires = snapshot.get("qr_updated_at"), snapshot.get("qr_expires_at")
        now = time.time()
        if not all(type(value) in (int, float) and 0 < value < 2**53 for value in (issued, expires)):
            return {"status": "expired"}
        if not issued <= now < expires <= issued + 60:
            return {"status": "expired"}
        qr = snapshot.get("qr_data_url")
        if not isinstance(qr, str) or len(qr) > 262144 or not qr.startswith(_PNG) or not base64.b64decode(qr[len(_PNG) :], validate=True).startswith(b"\x89PNG\r\n\x1a\n"):
            raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
        return {"status": "qr", "qr_data_url": qr, "expires_at": expires}
