"""Telegram Bot API polling with chat-scoped message IDs and no backlog drop."""

from __future__ import annotations

import asyncio
from typing import Any

from api.channels.core.base import IncomingMessage, MessageAdmission, OutgoingMessage
from api.channels.managed import HttpTextChannel, text_chunks
from api.channels.provider import ChannelWorkerError

_UPDATE_KINDS = ("message", "edited_message", "channel_post", "edited_channel_post")


class TelegramChannel(HttpTextChannel):
    channel_id = "telegram"
    retryable_ingress = True

    def __init__(self, credential: dict[str, str]) -> None:
        super().__init__(credential, credential["bot_id"])
        self._offset = 0

    async def _api(self, method: str, payload: dict[str, Any]) -> Any:
        data = await self.request("POST", f"https://api.telegram.org/bot{self.credential['bot_token']}/{method}", json=payload)
        if data.get("ok") is not True or "result" not in data:
            raise ChannelWorkerError("CHANNEL_PROVIDER_REQUEST_REJECTED")
        return data.get("result")

    async def start(self) -> None:
        await self.open_http()
        try:
            me = await self._api("getMe", {})
            if not isinstance(me, dict) or str(me.get("id")) != self.credential["bot_id"]:
                raise ChannelWorkerError("CHANNEL_PROVIDER_ACCOUNT_MISMATCH")
            webhook = await self._api("getWebhookInfo", {})
            if not isinstance(webhook, dict) or webhook.get("url"):
                raise ChannelWorkerError("CHANNEL_TELEGRAM_WEBHOOK_ACTIVE")
            self._task = asyncio.create_task(self._poll(), name="telegram-poller")
        except Exception:
            await self.stop()
            raise

    async def _poll(self) -> None:
        failures = 0
        while True:
            try:
                updates = await self._api("getUpdates", {"offset": self._offset, "timeout": 25, "limit": 50, "allowed_updates": list(_UPDATE_KINDS)})
                if not isinstance(updates, list):
                    raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
                for update in updates:
                    if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] < self._offset:
                        continue
                    admission = await self.handle_update(update)
                    if admission is MessageAdmission.RETRY:
                        await asyncio.sleep(0.5)
                        break
                    self._offset = max(self._offset, update["update_id"] + 1)
                failures = 0
            except Exception:
                failures += 1
                if failures >= 5:
                    return
                await asyncio.sleep(min(2**failures, 15))

    async def handle_update(self, update: dict[str, Any]) -> MessageAdmission:
        kinds = [kind for kind in _UPDATE_KINDS if kind in update]
        if len(kinds) != 1 or not isinstance(message := update[kinds[0]], dict):
            return MessageAdmission.DENIED
        chat = message.get("chat")
        if not isinstance(chat, dict) or type(chat.get("id")) is not int or chat["id"] == 0:
            return MessageAdmission.DENIED
        post = kinds[0] in {"channel_post", "edited_channel_post"}
        if post:
            if chat.get("type") != "channel" or chat["id"] >= 0:
                return MessageAdmission.DENIED
        elif chat.get("type") not in ("private", "group", "supergroup"):
            return MessageAdmission.DENIED
        # Only Telegram channel posts legitimately omit the sender. Never map
        # an anonymous group or a bot to a human allowed by the binding.
        if post and "from" not in message:
            sender_id = chat["id"]
        else:
            sender = message.get("from")
            if not isinstance(sender, dict) or sender.get("is_bot") is not False or type(sender.get("id")) is not int or sender["id"] <= 0 or str(sender["id"]) == self.credential["bot_id"]:
                return MessageAdmission.DENIED
            sender_id = sender["id"]
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            text = message.get("caption")
        if not isinstance(text, str) or not text.strip() or type(message.get("message_id")) is not int or message["message_id"] <= 0:
            return MessageAdmission.DENIED
        # Telegram IDs repeat in every chat; dedupe is per binding in the
        # worker. Preserve the reply's original ID as the suffix.
        incoming = IncomingMessage(
            channel=self.channel_id,
            account_id=self.account_id,
            chat_id=str(chat["id"]),
            chat_type="p2p" if chat["type"] == "private" else "group",
            message_id=f"{chat['id']}:{message['message_id']}",
            sender_id=str(sender_id),
            text=text,
        )
        return await self._dispatch(incoming)

    async def send(self, message: OutgoingMessage) -> None:
        if not message.chat_id.lstrip("-").isdecimal():
            raise ChannelWorkerError("CHANNEL_PROVIDER_DESTINATION_INVALID")
        for text in text_chunks(message.text, max_bytes=8000, encoding="utf-16-le"):
            payload: dict[str, Any] = {"chat_id": int(message.chat_id), "text": text}
            if message.reply_to_message_id:
                chat_id, separator, original_id = message.reply_to_message_id.rpartition(":")
                if not separator or chat_id != message.chat_id or not original_id.isdecimal():
                    raise ChannelWorkerError("CHANNEL_PROVIDER_REPLY_INVALID")
                payload["reply_parameters"] = {"message_id": int(original_id), "allow_sending_without_reply": True}
            result = await self._api("sendMessage", payload)
            if not isinstance(result, dict) or not isinstance(result.get("message_id"), int):
                raise ChannelWorkerError("CHANNEL_PROVIDER_RESPONSE_INVALID")
