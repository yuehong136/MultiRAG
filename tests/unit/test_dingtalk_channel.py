"""DingTalk transport behaviour that does not need a live tenant.

The websocket handshake cannot be exercised here. Everything after it can:
payload normalisation, the ack, the reply-target cache, and the worker
descriptor that builds the transport out of binding state.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from api.channel_runtime.schemas import RuntimeCredential
from api.channels.core.base import IncomingMessage
from api.channels.dingtalk.channel import DingTalkAccount, DingTalkChannel
from api.channels.dingtalk.provider import WORKER_PROVIDER
from api.channels.provider import ChannelWorkerError
from common.app_config import AppConfig


def _channel() -> DingTalkChannel:
    return DingTalkChannel(
        DingTalkAccount(
            account_id="account-aaaa",
            client_id="dingaaaaaaaaaaaaaaaa",
            client_secret="secret-aaaa-bbbb-cccc",
        )
    )


def _ack(message_id: str) -> dict[str, Any]:
    return {"code": 200, "headers": {"messageId": message_id, "contentType": "application/json"}, "message": "OK", "data": '{"response": null}'}


def _callback(**overrides: Any) -> str:
    body = {
        "conversationId": "cid-aaaa",
        "conversationType": "1",
        "senderStaffId": "user-aaaa",
        "msgId": "msg-aaaa",
        "text": {"content": "hello"},
        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=aaaa",
    }
    body.update(overrides)
    return json.dumps({"headers": {"messageId": "callback-aaaa"}, "data": json.dumps(body)})


@pytest.mark.asyncio
async def test_a_callback_becomes_one_normalized_message() -> None:
    channel = _channel()
    seen: list[Any] = []
    channel.set_message_handler(lambda message: _record(seen, message))

    await channel._handle_ws_payload(_callback())

    assert len(seen) == 1
    message = seen[0]
    assert message.channel == "dingtalk"
    assert message.chat_id == "cid-aaaa"
    assert message.sender_id == "user-aaaa"
    assert message.content == "hello"
    # Normalised into the vocabulary the bridge's policy check speaks, so the
    # private-chat-only toggle works the same on every provider.
    assert message.chat_type == "p2p"
    assert message.sender_type == "user"


@pytest.mark.asyncio
async def test_a_group_conversation_is_labelled_as_one() -> None:
    channel = _channel()
    seen: list[Any] = []
    channel.set_message_handler(lambda message: _record(seen, message))

    await channel._handle_ws_payload(_callback(conversationType="2"))

    assert seen[0].chat_type == "group"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"text": {"content": "   "}},
        {"conversationType": "unexpected"},
        {"senderStaffId": "", "senderId": "", "userId": ""},
        {"conversationId": "", "openConversationId": "", "chatId": "", "msgId": ""},
    ],
    ids=["blank-text", "unknown-chat-type", "no-sender", "no-conversation"],
)
async def test_an_unanswerable_callback_is_dropped_but_still_acked(overrides: dict[str, Any]) -> None:
    """An ignored callback gets a receipt without invoking the target."""

    channel = _channel()
    seen: list[Any] = []
    channel.set_message_handler(lambda message: _record(seen, message))
    acked: list[dict[str, Any]] = []
    channel._ws = _FakeWebSocket(acked)

    await channel._handle_ws_payload(_callback(**overrides))

    assert seen == []
    assert acked == [_ack("callback-aaaa")]


@pytest.mark.asyncio
async def test_the_reply_target_comes_from_the_message_not_from_a_chat_id() -> None:
    """A stream bot can only answer where it was spoken to."""

    channel = _channel()
    channel.set_message_handler(lambda message: _record([], message))

    with pytest.raises(ChannelWorkerError, match="CHANNEL_SESSION_WEBHOOK_UNKNOWN"):
        await channel.send(_outgoing("cid-aaaa", "answer"))

    await channel._handle_ws_payload(_callback())
    assert channel._session_webhooks["cid-aaaa"].startswith("https://oapi.dingtalk.com/")


@pytest.mark.asyncio
async def test_a_malformed_envelope_never_reaches_the_handler() -> None:
    channel = _channel()
    seen: list[Any] = []
    channel.set_message_handler(lambda message: _record(seen, message))

    await channel._handle_ws_payload("")
    await channel._handle_ws_payload(json.dumps(["not", "an", "object"]))
    await channel._handle_ws_payload(json.dumps({"data": json.dumps(["still", "not"])}))

    assert seen == []


def test_the_ticket_survives_an_endpoint_that_already_has_a_query() -> None:
    assert DingTalkChannel._build_ws_url("wss://host/connect", "t-aaaa") == "wss://host/connect?ticket=t-aaaa"
    # The endpoint DingTalk returns has been observed carrying its own query;
    # rebuilding the URL naively would drop it.
    assert DingTalkChannel._build_ws_url("wss://host/connect?a=1", "t-aaaa") == "wss://host/connect?a=1&ticket=t-aaaa"
    # An endpoint that already carries a ticket keeps its own.
    assert DingTalkChannel._build_ws_url("wss://host/connect?ticket=own", "t-aaaa") == "wss://host/connect?ticket=own"


def test_the_worker_descriptor_reads_only_the_generic_credential() -> None:
    """Written after CHN-P8, so it never had a legacy pair to fall back to.

    Those fields were Feishu's names living in a model every provider shares;
    CHN-P11 deleted them, so this now reads as the ordinary case rather than
    the disciplined one. What it still pins is that DingTalk's keys are just
    keys in the generic map, special-cased nowhere.
    """

    plan = WORKER_PROVIDER.build_managed(
        credential=RuntimeCredential.model_validate({"fields": {"client_id": "dingaaaaaaaaaaaaaaaa", "client_secret": "secret-aaaa-bbbb-cccc"}}),
        public_config={"robot_code": "robot-aaaa", "allowed_user_ids": ["user_a"]},
    )

    assert plan.account_id == "dingaaaaaaaaaaaaaaaa"
    assert plan.allowed_sender_ids == frozenset({"user_a"})
    assert isinstance(plan.channel, DingTalkChannel)

    # Another provider's credential is not a DingTalk credential. Before
    # CHN-P11 the danger was reading the legacy pair and connecting as whatever
    # Feishu app sat in it; now the same mistake would be reading someone
    # else's keys out of the shared map, so the check still earns its place.
    with pytest.raises(ChannelWorkerError):
        WORKER_PROVIDER.build_managed(
            credential=RuntimeCredential.model_validate({"fields": {"app_id": "cli_unused", "app_secret": "unused-aaaa"}}),
            public_config={"robot_code": "robot-aaaa"},
        )


def test_a_malformed_allowlist_fails_closed() -> None:
    credential = RuntimeCredential.model_validate({"fields": {"client_id": "dingaaaaaaaaaaaaaaaa", "client_secret": "secret-aaaa-bbbb-cccc"}})
    for allowlist in ("user_a", [""], [1]):
        with pytest.raises(ChannelWorkerError):
            WORKER_PROVIDER.build_managed(credential=credential, public_config={"allowed_user_ids": allowlist})


def test_tuning_comes_from_this_providers_own_config_section() -> None:
    tuning = WORKER_PROVIDER.tuning(AppConfig())

    # Renewing after the lease expires would let another runner take a lease
    # this one still believes it holds.
    assert tuning.leader_renew_seconds < tuning.leader_ttl_seconds
    assert tuning.queue_size > 0
    assert tuning.worker_concurrency > 0


def _outgoing(chat_id: str, content: str) -> Any:
    from api.channels.core.base import OutgoingMessage

    return OutgoingMessage(chat_id=chat_id, content=content)


async def _record(sink: list[Any], message: Any) -> None:
    sink.append(message)


class _FakeWebSocket:
    closed = False

    def __init__(self, sink: list[dict[str, Any]]) -> None:
        self._sink = sink

    async def send_json(self, payload: dict[str, Any]) -> None:
        self._sink.append(payload)


@pytest.mark.parametrize(
    ("envelope", "extra", "expected_id", "expected_ack"),
    [
        ({"headers": {"messageId": "delivery-1"}}, {"msgId": "native"}, "native", "delivery-1"),
        ({"msgId": "outer-native", "messageId": "outer-delivery"}, {}, "outer-native", "outer-delivery"),
        ({}, {"msgId": "native"}, "native", "native"),
        ({"messageId": "outer-delivery"}, {"messageId": "inner-delivery"}, "callback:outer-delivery", "outer-delivery"),
        ({}, {"messageId": "inner-delivery"}, "callback:inner-delivery", "inner-delivery"),
    ],
)
async def test_callback_identity_and_ack(envelope: dict[str, Any], extra: dict[str, str], expected_id: str, expected_ack: str) -> None:
    channel = _channel()
    seen: list[Any] = []
    acked: list[dict[str, Any]] = []
    channel._ws = _FakeWebSocket(acked)
    channel.set_message_handler(lambda message: _record(seen, message))

    await channel._handle_ws_payload(json.dumps({**envelope, "data": {"chatId": "chat", "conversationType": "1", "senderId": "user", "content": "question", **extra}}))

    assert [message.message_id for message in seen] == [expected_id]
    assert acked == [_ack(expected_ack)]


async def test_idless_callback_has_stable_content_and_time_identity() -> None:
    channel = _channel()
    seen: list[Any] = []
    channel.set_message_handler(lambda message: _record(seen, message))
    body = {"openConversationId": "room", "conversationType": "1", "senderId": "user", "content": {"recognition": " question "}, "eventTime": 123}
    for patch in ({}, {}, {"eventTime": 124}, {"senderId": "other"}, {"openConversationId": "other"}, {"content": "other"}):
        await channel._handle_ws_payload(json.dumps({"data": {**body, **patch}}))
    ids = [message.message_id for message in seen]
    assert ids[0].startswith("fallback:") and ids[0] == ids[1]
    assert len(set(ids)) == 5
    no_delivery_id = {"msgId": "one-message-chat", "senderId": "user", "text": "hello", "conversationType": "1"}
    await channel._handle_ws_payload(json.dumps({"data": no_delivery_id}))
    assert seen[-1].chat_id == "one-message-chat"


async def test_callback_retries_when_admission_raises() -> None:
    channel = _channel()
    acked: list[dict[str, Any]] = []
    channel._ws = _FakeWebSocket(acked)

    async def reject(message: IncomingMessage) -> None:
        raise RuntimeError("temporary ingress failure")

    channel.set_message_handler(reject)
    await channel._handle_ws_payload(_callback())
    assert acked == []
    channel.set_message_handler(lambda message: _record([], message))
    await channel._handle_ws_payload(_callback())
    assert acked == [_ack("callback-aaaa")]
