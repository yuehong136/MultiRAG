"""CHN-P19 managed pairing, event admission and isolation."""

from __future__ import annotations

import hmac
import json
import time

import pytest

from api.channel_runtime.schemas import RuntimeCredential
from api.channels.core.base import IncomingMessage, MessageAdmission
from api.channels.provider import ChannelWorkerError
from api.channels.whatsapp.channel import WhatsAppChannel, _build, _default_gateway_base_url
from api.channels.whatsapp.gateway import gateway_credentials
from api.channels.whatsapp.provider import WORKER_PROVIDER


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> WhatsAppChannel:
    monkeypatch.setenv("WHATSAPP_GATEWAY_BASE_URL", "http://127.0.0.1:3005")
    return _build("a" * 64, {"gateway_token": "b" * 64})


def test_scoped_gateway_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHATSAPP_GATEWAY_TOKEN", raising=False)
    with pytest.raises(ValueError, match="NOT_CONFIGURED"):
        gateway_credentials("tenant", "channel", "binding", 1)
    key = "fixture-only-" * 4
    monkeypatch.setenv("WHATSAPP_GATEWAY_TOKEN", key)
    fields = gateway_credentials("tenant", "channel", "binding", 1)
    assert fields == gateway_credentials("tenant", "channel", "binding", 1)
    assert fields["gateway_token"] == hmac.new(key.encode(), fields["session_key"].encode(), "sha256").hexdigest()
    assert key not in str(fields)
    for args in (("other", "channel", "binding", 1), ("tenant", "other", "binding", 1), ("tenant", "channel", "other", 1), ("tenant", "channel", "binding", 2)):
        other = gateway_credentials(*args)
        assert all(other[field] != value for field, value in fields.items())


@pytest.mark.parametrize("origin", ["http://external.invalid", "https://secret@localhost", "https://localhost/query", "http://localhost:0", "http://localhost?leak"])
def test_gateway_origin_is_server_configured(monkeypatch: pytest.MonkeyPatch, origin: str) -> None:
    monkeypatch.setenv("WHATSAPP_GATEWAY_BASE_URL", origin)
    with pytest.raises(ValueError):
        _default_gateway_base_url()


def test_worker_requires_exact_private_credential(channel: WhatsAppChannel) -> None:
    fields = {"session_key": channel.account_id, "gateway_token": channel.account.gateway_token}
    credential = RuntimeCredential(fields=fields)
    assert WORKER_PROVIDER.build_managed(credential=credential, public_config={}).account_id == channel.account_id
    assert channel.account.gateway_token not in repr(channel.account)
    with pytest.raises(ChannelWorkerError):
        WORKER_PROVIDER.build_managed(credential=credential, public_config={"account_id": "spoof"})
    for bad in ({}, {**fields, "token": "account"}, {**fields, "session_key": "../other"}, {**fields, "gateway_token": "missing"}):
        with pytest.raises(ChannelWorkerError):
            WORKER_PROVIDER.build_managed(credential=RuntimeCredential(fields=bad), public_config={})


def test_pairing_projection_is_fresh_scoped_and_minimal(channel: WhatsAppChannel) -> None:
    now = time.time()
    data = "data:image/png;base64,iVBORw0KGgo="
    snapshot = {"session_key": channel.account_id, "status": "qr", "qr_updated_at": now - 1, "qr_expires_at": now + 12, "qr_data_url": data, "secret": "hidden"}
    with pytest.raises(ChannelWorkerError):
        channel._apply_snapshot({**snapshot, "session_key": "other"})
    channel._apply_snapshot(snapshot)
    assert channel.get_status_snapshot(snapshot) == {"status": "qr", "expires_at": now + 12, "qr_data_url": data}
    for ts in (None, True, float("nan"), float("inf"), 10**400, now - 1, now + 61):
        assert channel.get_status_snapshot({**snapshot, "qr_expires_at": ts}) == {"status": "expired"}
    for invalid in ("data:text/html;base64,iVBORw0KGgo=", "data:image/png;base64,ZmFrZQ==", "untrusted"):
        with pytest.raises(ChannelWorkerError):
            channel.get_status_snapshot({**snapshot, "qr_data_url": invalid})
    channel._apply_snapshot({**snapshot, "status": "connected"})
    assert channel.get_status_snapshot(snapshot) == {"status": "connected"}


@pytest.mark.asyncio
async def test_event_cursor_advances_after_admission_and_survives_replay(channel: WhatsAppChannel) -> None:
    accepted: list[IncomingMessage] = []

    async def handler(message: IncomingMessage) -> MessageAdmission:
        accepted.append(message)
        return MessageAdmission.RETRY if len(accepted) == 1 else MessageAdmission.ACCEPTED

    channel.set_message_handler(handler)
    snapshot = {"session_key": channel.account_id, "status": "connected", "event_cursor": 9}
    channel._apply_snapshot(snapshot)
    assert channel._events_ws_url().endswith("?after=0")
    event = {"kind": "message", "message_id": "same", "seq": 3, "chat_type": "dm", "chat_id": "chat", "sender_id": "sender", "text": "incoming"}
    for bad in ({"seq": True}, {"sender_id": ""}, {"session_key": "other"}, {"chat_type": "unknown"}):
        await channel._handle_event_item({**event, **bad})
    assert not accepted
    frame = json.dumps({"type": "event", "data": event})
    with pytest.raises(ChannelWorkerError, match="WHATSAPP_ADMISSION_RETRY"):
        await channel._handle_ws_payload(frame)
    assert channel._events_ws_url().endswith("?after=0")
    await channel._handle_ws_payload(frame)
    await channel._handle_ws_payload(frame)
    assert channel._events_ws_url().endswith("?after=3")
    await channel._handle_event_item({**event, "seq": 4, "chat_id": "other", "chat_type": "group"})
    assert len(accepted) == 3
    assert all(message.sender_type == "user" for message in accepted)
    assert accepted[0].request_id == accepted[1].request_id != accepted[2].request_id
    assert [m.chat_type for m in accepted] == ["p2p", "p2p", "group"]
    channel._apply_snapshot({**snapshot, "event_cursor": 0})
    assert channel._events_ws_url().endswith("?after=0")
