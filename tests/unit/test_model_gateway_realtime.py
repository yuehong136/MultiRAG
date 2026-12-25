"""Live transcription over real sockets: OpenAI's SDK on one side, a service that answers like OpenAI's on the other.

The service is ``tests.support.live_transcription``.
"""

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx
import openai
import pytest
from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

from api.model_gateway import loops, overload, realtime
from api.model_gateway.app import create_app
from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.health import CREDENTIAL, HEALTHY, MODEL_GONE, UNHEALTHY, HealthChecker, HealthTarget
from api.model_gateway.limits import Limits, MemoryLimiter
from api.model_gateway.pricing import ModelPrice, Rates
from api.model_gateway.router import Router
from api.model_gateway.store import RequestLogEntry, ResolvedModel
from common.app_config import ModelGatewayConfig
from tests.support.live_transcription import PIECE, SOUND, Service, listening
from tests.support.model_gateway import QUIET
from tests.support.served import served
from tests.unit.test_model_gateway_health import Store
from tests.unit.test_model_gateway_relay import AUTH, FakeStore

LIVE_ID, BACKUP_ID, FILE_ID = "5" * 32, "6" * 32, "7" * 32
_PER_SECOND = Decimal("0.000283333333333")


def _model(root: str, model_id: str = LIVE_ID, *, name: str = "live", upstream_name: str = "gpt-live-transcribe", **extra: Any) -> ResolvedModel:
    price = ModelPrice(base=Rates(input=Decimal(0)), per_second=_PER_SECOND)
    return ResolvedModel(model_id, name, "speech2text", UpstreamTarget(model_id, "OpenAI", upstream_name, root, "upstream-key"), price=price, **extra)


@asynccontextmanager
async def _gateway(models: dict[str, Any], *, caller: dict[str, Any] | None = None, **settings: Any) -> AsyncIterator[tuple[str, FakeStore]]:
    """The data plane on its real server; its request logs are complete once this is left."""
    store = FakeStore()
    store.models.update(models)
    store.caller = dataclasses.replace(store.caller, allowed_model_ids=store.caller.allowed_model_ids | {LIVE_ID, BACKUP_ID, FILE_ID}, **(caller or {}))
    config = ModelGatewayConfig(**{**QUIET, "enabled": True, "http_port": 0, **settings})
    running = served(create_app(store=store, config=config, limiter=MemoryLimiter(store.quota_used_since, window_start=store.open_quota_window)), config)
    # Waited for in another thread: the service the gateway talks to runs on this loop and must be able to answer meanwhile.
    port = await asyncio.to_thread(running.__enter__)
    try:
        yield f"ws://127.0.0.1:{port}/v1/realtime", store
    finally:
        await asyncio.to_thread(running.__exit__, None, None, None)


def _update(model: str | None = "live", **transcription: Any) -> dict[str, Any]:
    named = {**({"model": model} if model is not None else {}), **transcription}
    return {"type": "session.update", "session": {"type": "transcription", "audio": {"input": {"format": {"type": "audio/pcm", "rate": 24000}, "transcription": named, "turn_detection": None}}}}


async def _tell(connection: ClientConnection, event: dict[str, Any]) -> None:
    await connection.send(json.dumps(event))


async def _next(connection: ClientConnection) -> dict[str, Any]:
    return json.loads(await asyncio.wait_for(connection.recv(), 10))


async def _closed(connection: ClientConnection) -> tuple[int, str]:
    with pytest.raises(ConnectionClosed):
        while True:
            await asyncio.wait_for(connection.recv(), 15)
    assert connection.close_code is not None
    return connection.close_code, connection.close_reason or ""


def _only(store: FakeStore) -> RequestLogEntry:
    assert len(store.records) == 1
    return store.records[0]


async def test_openais_sdk_transcribes_live_audio_through_the_gateway():
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            client = openai.AsyncOpenAI(api_key="caller-key", base_url=url.replace("ws://", "http://").removesuffix("/realtime"), websocket_base_url=url.removesuffix("/realtime"))
            async with client.realtime.connect(extra_query={"intent": "transcription"}) as connection:
                kinds, text = [], ""
                await connection.session.update(session=_update(prompt="orders", keywords=["Tuesday"])["session"])
                for _ in range(3):
                    await connection.input_audio_buffer.append(audio=PIECE)
                await connection.input_audio_buffer.commit()
                async for event in connection:
                    kinds.append(event.type)
                    if event.type == "conversation.item.input_audio_transcription.delta":
                        text += event.delta or ""
                    if event.type == "conversation.item.input_audio_transcription.completed":
                        assert event.usage.seconds == 3
                        break

    # One beginning, though the gateway greeted the caller before it knew which service would.
    assert kinds == [
        "session.created",
        "session.updated",
        *["conversation.item.input_audio_transcription.delta"] * 3,
        "input_audio_buffer.committed",
        "conversation.item.input_audio_transcription.completed",
    ]
    assert text == "word1 word2 word3 "
    handshake = service.handshakes[0]
    assert (handshake.path, handshake.headers["authorization"]) == ("/v1/realtime?intent=transcription", "Bearer upstream-key")
    assert loops.mark(LIVE_ID) in handshake.headers[loops.VISITED_HEADER]
    # Everything the caller said of its session goes on; only the model has the service's name.
    assert service.events[0]["session"] == {**_update("gpt-live-transcribe", prompt="orders", keywords=["Tuesday"])["session"]}
    record = _only(store)
    assert (record.endpoint, record.model, record.upstream_model_name, record.status_code, record.error_type, record.stream) == ("realtime", "live", "gpt-live-transcribe", 200, None, True)
    assert (record.usage.audio_seconds, record.usage.total_tokens, record.cost, record.first_token_ms) == (3, None, 3 * _PER_SECOND, None)
    assert [attempt.status_code for attempt in record.attempts] == [200] and record.client == "OpenAI SDK"


async def test_voice_detection_and_the_times_it_reports_are_the_services_own():
    detection = {"type": "server_vad", "prefix_padding_ms": 300, "silence_duration_ms": 200, "threshold": 0.4}
    service = Service(known=("gpt-transcribe",))
    async with listening(service) as root:
        async with _gateway({"live": _model(root, upstream_name="gpt-transcribe")}) as (url, store):
            client = openai.AsyncOpenAI(api_key="caller-key", base_url=url.replace("ws://", "http://").removesuffix("/realtime"), websocket_base_url=url.removesuffix("/realtime"))
            async with client.realtime.connect(extra_query={"intent": "transcription"}) as connection:
                session = _update()["session"]
                session["audio"]["input"]["turn_detection"] = detection
                await connection.session.update(session=session)
                # Half a second of quiet, a second of speech, and again; the caller never commits.
                for piece in [*[PIECE] * 5, *[SOUND] * 10, *[PIECE] * 5, *[SOUND] * 10, *[PIECE] * 2]:
                    await connection.input_audio_buffer.append(audio=piece)
                times: dict[str, list[int]] = {}
                said: dict[str, str] = {}
                async for event in connection:
                    if event.type == "input_audio_buffer.speech_started":
                        times[event.item_id] = [event.audio_start_ms]
                    elif event.type == "input_audio_buffer.speech_stopped":
                        times[event.item_id].append(event.audio_end_ms)
                    elif event.type == "conversation.item.input_audio_transcription.completed":
                        said[event.item_id] = event.transcript
                        if len(said) == 2:
                            break

    # The times are passed on as the service gave them, padding and silence included.
    assert (times, said) == ({"item_0": [200, 1700], "item_1": [1700, 3200]}, {"item_0": "sentence 0", "item_1": "sentence 1"})
    assert service.events[0]["session"]["audio"]["input"]["turn_detection"] == detection
    record = _only(store)
    assert (record.status_code, record.usage.audio_seconds, record.usage.source, record.cost) == (200, 4, "reported", 4 * _PER_SECOND)


async def test_a_model_named_in_the_address_opens_the_session_at_the_service_at_once():
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            # As OpenAI's Node SDK does it: with the model and without an intent.
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                first = await _next(connection)
                # The model need not be said again.
                await _tell(connection, _update(None, language="de"))
                assert (await _next(connection))["type"] == "session.updated"

    assert first["session"]["id"] == "sess_service"
    assert service.models == ["gpt-live-transcribe"] and service.events[0]["session"]["audio"]["input"]["transcription"]["language"] == "de"
    # Nothing was transcribed, so there is nothing the service could have reported.
    record = _only(store)
    assert (record.status_code, record.error_type, record.usage.source, record.cost) == (200, None, "unavailable", None)


async def test_a_browser_gives_its_key_as_a_subprotocol_and_never_gets_it_back():
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?intent=transcription&model=live", subprotocols=["realtime", "openai-insecure-api-key.caller-key"]) as connection:  # type: ignore[list-item]
                assert connection.subprotocol == "realtime"
                assert (await _next(connection))["type"] == "session.created"
    assert _only(store).key_name == "eval-runner"


@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer somebody-else"}])
async def test_a_session_without_a_valid_key_is_closed_the_way_openai_closes_it(headers: dict[str, str]):
    async with _gateway({}) as (url, store):
        async with connect(f"{url}?intent=transcription", additional_headers=headers) as connection:
            refusal = await _next(connection)
            closed = await _closed(connection)

    assert (refusal["type"], refusal["error"]["code"]) == ("error", "invalid_api_key")
    assert closed == (3000, "invalid_request_error.invalid_api_key")
    assert store.records == []


@pytest.mark.parametrize(
    ("query", "model", "code", "says"),
    [
        ("intent=transcription", "nobody", "model_not_found", "nobody"),
        ("intent=transcription", "forbidden", "model_not_allowed", "forbidden"),
        ("intent=transcription", "files", "model_endpoint_mismatch", "/v1/audio/transcriptions"),
        ("intent=transcription", "chat-default", "model_endpoint_mismatch", ""),
        ("model=chat-default", None, "model_endpoint_mismatch", ""),
        ("intent=conversation&model=live", None, "unsupported_session", "intent=transcription"),
        ("", None, "unsupported_session", "intent=transcription"),
    ],
)
async def test_a_session_that_cannot_be_served_is_refused_before_any_service_is_called(query: str, model: str | None, code: str, says: str):
    service = Service()
    async with listening(service) as root:
        models = {"live": _model(root), "files": _model(root, FILE_ID, upstream_name="whisper-1"), "forbidden": _model(root, "9" * 32)}
        async with _gateway(models) as (url, store):
            async with connect(f"{url}?{query}", additional_headers=AUTH) as connection:
                if model is not None:
                    assert (await _next(connection))["type"] == "session.created"
                    await _tell(connection, _update(model))
                refusal = await _next(connection)
                closed = await _closed(connection)

    assert refusal["error"]["code"] == code and says in refusal["error"]["message"]
    assert closed == (4000, f"invalid_request_error.{code}")
    assert service.handshakes == []
    assert (_only(store).error_code, _only(store).endpoint) == (code, "realtime")


async def test_a_session_keeps_its_model_and_other_events_that_cannot_be_read_never_reach_the_service():
    service = Service(known=("gpt-live-transcribe", "other"))
    async with listening(service) as root:
        async with _gateway({"live": _model(root), "other": _model(root, BACKUP_ID, upstream_name="other")}) as (url, _store):
            async with connect(f"{url}?intent=transcription&model=live", additional_headers=AUTH) as connection:
                assert (await _next(connection))["type"] == "session.created"
                await _tell(connection, {**_update("other"), "event_id": "mine"})
                fixed = await _next(connection)
                # The same request spelled so that a search of the text would not find it.
                await connection.send(json.dumps(_update("other")).replace("session.update", "session\\u002eupdate"))
                spelled = await _next(connection)
                await connection.send(json.dumps(_update("other")).encode())
                binary = await _next(connection)
                await connection.send('{"type": "session.update", "session": ')
                broken = await _next(connection)
                await _tell(connection, {"type": "session.update", "session": {"type": "transcription", "audio": {"input": {"transcription": {"model": "live"}}}}})
                assert (await _next(connection))["type"] == "session.updated"

    assert (fixed["error"]["code"], fixed["error"]["event_id"], fixed["error"]["param"]) == ("session_model_fixed", "mine", "session.audio.input.transcription.model")
    assert [event["error"]["code"] for event in (spelled, binary, broken)] == ["session_model_fixed", "invalid_event", "invalid_json"]
    assert service.models == ["gpt-live-transcribe"]


async def test_what_the_caller_was_sent_and_never_committed_is_committed_when_it_leaves():
    """A live model sends its text first and says what it cost when the audio is committed."""
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?intent=transcription", additional_headers=AUTH) as connection:
                await _next(connection)
                await _tell(connection, _update())
                await _next(connection)
                for _ in range(2):
                    await _tell(connection, {"type": "input_audio_buffer.append", "audio": PIECE})
                assert (await _next(connection))["delta"] == "word1 "

    assert [event["type"] for event in service.events][-1] == "input_audio_buffer.commit"
    assert (_only(store).usage.audio_seconds, _only(store).cost, _only(store).error_type) == (2, 2 * _PER_SECOND, None)


async def test_the_turns_of_a_session_are_added_up():
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                await _tell(connection, _update())
                for pieces in (1, 3):
                    for _ in range(pieces):
                        await _tell(connection, {"type": "input_audio_buffer.append", "audio": PIECE})
                    await _tell(connection, {"type": "input_audio_buffer.commit"})
                # The caller leaves without waiting for the text it asked for.
                await _next(connection)

    assert (_only(store).usage.audio_seconds, _only(store).usage.details) == (4, {"audio_seconds": 4})


async def test_a_deployment_whose_key_is_refused_hands_the_session_to_the_next_one():
    refusing, serving = Service(key="another-key"), Service()
    async with listening(refusing) as first, listening(serving) as second:
        async with _gateway({"live": [_model(first, order=1), _model(second, BACKUP_ID, order=2)]}) as (url, store):
            async with connect(f"{url}?intent=transcription&model=live", additional_headers=AUTH) as connection:
                assert (await _next(connection))["type"] == "session.created"

    assert (len(refusing.handshakes), len(serving.handshakes)) == (1, 1)
    record = _only(store)
    assert ([(attempt.status_code, attempt.error_code) for attempt in record.attempts], record.upstream_model_id) == ([(502, "upstream_auth_error"), (200, None)], BACKUP_ID)


async def test_a_refused_provider_key_and_a_service_that_is_not_there_are_not_the_callers_fault():
    async with listening(Service(key="another-key")) as root:
        models = {"live": _model(root), "gone": _model("http://127.0.0.1:9/v1", BACKUP_ID, name="gone")}
        async with _gateway(models, connect_timeout_seconds=3) as (url, store):
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                refused = await _next(connection)
                assert await _closed(connection) == (1011, "upstream_error.upstream_auth_error")
            async with connect(f"{url}?model=gone", additional_headers=AUTH) as connection:
                gone = await _next(connection)

    assert refused["error"]["code"] == "upstream_auth_error"
    # The service's own words may name its key.
    assert "sk-secret" not in json.dumps(refused)
    assert gone["error"]["code"] in ("upstream_unreachable", "upstream_timeout")
    assert [record.status_code // 100 for record in store.records] == [5, 5]


@pytest.mark.parametrize(
    ("ending", "closed", "log"),
    [
        ("vanish", (1011, "upstream_error.upstream_stream_error"), ("upstream_error", "upstream_stream_error")),
        ("expire", (4000, "invalid_request_error.session_expired"), ("upstream_rejected", "session_expired")),
        ("forbid", (1008, "not allowed"), ("upstream_rejected", "closed_1008")),
    ],
)
async def test_a_session_the_service_ends_is_ended_for_the_caller_with_the_reason(ending: str, closed: tuple[int, str], log: tuple[str, str]):
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                await _tell(connection, _update())
                for _ in range(2):
                    await _tell(connection, {"type": "input_audio_buffer.append", "audio": PIECE})
                await _tell(connection, {"type": "input_audio_buffer.commit"})
                while (await _next(connection))["type"] != "conversation.item.input_audio_transcription.completed":
                    pass
                service.on_commit = ending
                await _tell(connection, {"type": "input_audio_buffer.commit"})
                assert await _closed(connection) == closed

    record = _only(store)
    # What was transcribed before is still charged, and the log says that it is not all.
    assert ((record.error_type, record.error_code), record.usage.audio_seconds, record.cost, record.usage.source) == (log, 2, 2 * _PER_SECOND, "unavailable")


async def test_a_session_ends_at_the_longest_time_a_call_may_take():
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}, total_timeout_seconds=1.5) as (url, store):
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                await _tell(connection, _update())
                await _tell(connection, {"type": "input_audio_buffer.append", "audio": PIECE})
                assert await _closed(connection) == (4000, "invalid_request_error.session_expired")

    assert (_only(store).error_code, _only(store).usage.audio_seconds) == ("upstream_timeout", 1)


async def test_a_turn_that_failed_without_a_cost_leaves_the_account_incomplete():
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                await _tell(connection, _update())
                for ending in ("completed", "failed"):
                    service.on_commit = "answer" if ending == "completed" else "fail"
                    await _tell(connection, {"type": "input_audio_buffer.append", "audio": PIECE})
                    await _tell(connection, {"type": "input_audio_buffer.commit"})
                    while not (await _next(connection))["type"].endswith(ending):
                        pass

    record = _only(store)
    assert (record.error_type, record.usage.audio_seconds, record.usage.source) == (None, 1, "unavailable")


def test_audio_is_committed_for_a_caller_only_when_its_own_commit_does_not_cover_it():
    def event(kind: str, item: str) -> dict[str, str]:
        return {"type": kind, "item_id": item}

    ledger = realtime.Ledger()
    delta, committed = "conversation.item.input_audio_transcription.delta", "input_audio_buffer.committed"
    ledger.received(event(delta, "a"))
    assert ledger.uncommitted and not ledger.settled
    ledger.sent("input_audio_buffer.commit")
    ledger.received(event(delta, "a"))
    # The caller's commit is on its way; a second one would be refused as empty.
    assert not ledger.uncommitted and not ledger.settled
    ledger.received(event(delta, "b"))
    ledger.received(event(committed, "a"))
    assert ledger.uncommitted
    ledger.sent("input_audio_buffer.commit")
    ledger.received({"type": "error", "error": {"code": "input_audio_buffer_commit_empty"}})
    ledger.received({**event("conversation.item.input_audio_transcription.completed", "a"), "usage": {"type": "duration", "seconds": 3}})
    assert ledger.settled and (ledger.account.audio_seconds, ledger.account.source) == (3, "reported")


async def test_half_an_emoji_in_an_event_neither_ends_the_session_nor_makes_it_free():
    """JavaScript cuts strings between the halves of an emoji and writes such a half as an escape, which is valid JSON."""
    service = Service()
    async with listening(service) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?intent=transcription", additional_headers=AUTH) as connection:
                await _next(connection)
                await _tell(connection, _update(prompt="orders \ud83d"))
                assert (await _next(connection))["type"] == "session.updated"
                await _tell(connection, {"type": "input_audio_buffer.append", "audio": PIECE})
                assert (await _next(connection))["delta"] == "word1 "
                await _tell(connection, {**_update("other \ud83d"), "event_id": "mine \ud83d"})
                refused = await _next(connection)

    assert (refused["error"]["code"], refused["error"]["event_id"]) == ("session_model_fixed", "mine \ud83d")
    assert service.events[0]["session"]["audio"]["input"]["transcription"]["prompt"] == "orders \ud83d"
    assert (_only(store).status_code, _only(store).error_type, _only(store).usage.audio_seconds) == (200, None, 1)


async def _until(happened: Callable[[], bool], seconds: float = 15.0) -> None:
    for _ in range(int(seconds / 0.02)):
        if happened():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it did not happen in time")


async def test_a_caller_that_gives_up_while_its_session_is_opened_is_not_waited_for():
    """A socket to the service that outlived its caller would add up: on Windows 512 of them end the process."""
    open_now, opened = 0, 0

    async def slow(connection: ServerConnection) -> None:
        nonlocal open_now, opened
        open_now, opened = open_now + 1, opened + 1
        # Accepted, and never a word.
        await connection.wait_closed()
        open_now -= 1

    async with listening(slow) as root:
        async with _gateway({"live": _model(root)}, caller={"limits": Limits(max_parallel=1)}) as (url, store):
            for attempt in range(3):
                async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                    await _tell(connection, _update())
                    await _until(lambda: opened > attempt)
                await _until(lambda: len(store.records) > attempt and not open_now, 3)

    # Each took the only place the key has, and gave it back when it left.
    assert [record.status_code for record in store.records] == [499] * 3


async def test_what_is_said_while_a_session_is_opened_reaches_the_service_in_order():
    greet = asyncio.Event()
    service = Service()

    async def hesitant(connection: ServerConnection) -> None:
        await greet.wait()
        await service(connection)

    async with listening(hesitant) as root:
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                await _tell(connection, _update())
                for _ in range(3):
                    await _tell(connection, {"type": "input_audio_buffer.append", "audio": PIECE})
                await asyncio.sleep(0.3)
                greet.set()
                await _tell(connection, {"type": "input_audio_buffer.commit"})
                while not (await _next(connection))["type"].endswith("completed"):
                    pass

    assert [event["type"].rpartition(".")[2] for event in service.events] == ["update", "append", "append", "append", "commit"]
    assert _only(store).usage.audio_seconds == 3


async def test_a_caller_that_reads_nothing_any_more_loses_its_session_and_its_place(monkeypatch: pytest.MonkeyPatch):
    gates: list[overload.ConnectionGate] = []

    class Gate(overload.ConnectionGate):
        def __init__(self, limit: int) -> None:
            super().__init__(limit)
            gates.append(self)

    async def flooding(connection: ServerConnection) -> None:
        await connection.send(json.dumps({"type": "session.created", "session": {}}))
        with contextlib.suppress(ConnectionClosed):
            while True:
                await connection.send(json.dumps({"type": "conversation.item.input_audio_transcription.delta", "item_id": "a", "delta": "x" * 4000}))

    monkeypatch.setattr(overload, "ConnectionGate", Gate)
    monkeypatch.setattr(overload, "_FAREWELL_SECONDS", 1.0)
    monkeypatch.setattr(realtime, "SETTLE_SECONDS", 0.5)
    monkeypatch.setattr(realtime, "CLOSE_SECONDS", 0.5)
    async with listening(flooding) as root:
        async with _gateway({"live": _model(root)}, stream_idle_timeout_seconds=1, max_connections=3) as (url, store):
            deaf = await connect(f"{url}?model=live", additional_headers=AUTH, ping_interval=None)
            deaf.transport.pause_reading()
            await _until(lambda: bool(store.records))
            await _until(lambda: not gates[0].open)
            deaf.transport.abort()

    # Text was sent for audio whose cost the service was never able to tell.
    assert _only(store).usage.source == "unavailable"


async def test_a_service_that_takes_nothing_any_more_ends_the_session(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(realtime, "CLOSE_SECONDS", 0.5)

    async def deaf(connection: ServerConnection) -> None:
        await connection.send(json.dumps({"type": "session.created", "session": {}}))
        connection.transport.pause_reading()  # type: ignore[attr-defined]
        await asyncio.sleep(30)

    async with listening(deaf) as root:
        async with _gateway({"live": _model(root)}, stream_idle_timeout_seconds=1) as (url, store):
            async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                await _next(connection)

                async def talk() -> None:
                    while True:
                        await _tell(connection, {"type": "input_audio_buffer.append", "audio": "A" * 100_000})
                        # A send that is taken at once does not yield, and this loop also has to read the farewell.
                        await asyncio.sleep(0)

                talking = asyncio.create_task(talk())
                assert await _closed(connection) == (1011, "upstream_error.upstream_timeout")
                await asyncio.gather(talking, return_exceptions=True)

    assert (_only(store).error_type, _only(store).error_code) == ("upstream_error", "upstream_timeout")


async def test_a_key_that_cannot_be_checked_is_answered_like_any_other_fault_of_the_gateway(monkeypatch: pytest.MonkeyPatch):
    async def broken(self: FakeStore, credential: str | None) -> Any:
        raise OSError("the database is away")

    monkeypatch.setattr(FakeStore, "authenticate", broken)
    async with _gateway({}) as (url, store):
        async with connect(f"{url}?intent=transcription", additional_headers=AUTH) as connection:
            told = await _next(connection)
            closed = await _closed(connection)

    assert (told["error"]["code"], closed) == ("internal_error", (1011, "server_error.internal_error"))
    assert "database" not in json.dumps(told) and store.records == []


async def test_a_session_holds_its_place_until_it_ends():
    async with listening(Service()) as root:
        async with _gateway({"live": _model(root)}, caller={"limits": Limits(max_parallel=1)}) as (url, store):
            for ended in range(2):
                async with connect(f"{url}?model=live", additional_headers=AUTH) as connection:
                    assert (await _next(connection))["type"] == "session.created"
                    async with connect(f"{url}?model=live", additional_headers=AUTH) as second:
                        assert (await _next(second))["error"]["code"] == "concurrency_limit_exceeded"
                        assert await _closed(second) == (4000, "requests.concurrency_limit_exceeded")
                for _wait in range(500):
                    if sum(record.status_code == 200 for record in store.records) > ended:
                        break
                    await asyncio.sleep(0.02)

    assert sorted(record.status_code for record in store.records) == [200, 200, 429, 429]


async def test_a_caller_that_names_no_model_is_not_waited_for_without_end(monkeypatch: pytest.MonkeyPatch):
    async with listening(Service()) as root:
        monkeypatch.setattr(realtime, "NAMING_SECONDS", 1.0)
        async with _gateway({"live": _model(root)}) as (url, store):
            async with connect(f"{url}?intent=transcription", additional_headers=AUTH) as silent:
                await _next(silent)
                assert (await _next(silent))["error"]["code"] == "missing_model"
                assert await _closed(silent) == (4000, "invalid_request_error.missing_model")
            monkeypatch.setattr(realtime, "NAMING_SECONDS", 30.0)
            async with connect(f"{url}?intent=transcription", additional_headers=AUTH) as talking:
                await _next(talking)
                # Audio is held until it is known where to send it, but not any amount of it.
                for _ in range(12):
                    await _tell(talking, {"type": "input_audio_buffer.append", "audio": "A" * 100_000})
                assert (await _next(talking))["error"]["code"] == "missing_model"

    assert [record.error_code for record in store.records] == ["missing_model"] * 2


async def test_a_model_for_live_audio_is_checked_by_opening_a_session_without_audio():
    healthy, keyless, without = Service(), Service(key="another-key"), Service(known=())
    async with listening(healthy) as first, listening(keyless) as second, listening(without) as third:

        def target(model_id: str, root: str) -> HealthTarget:
            return HealthTarget("tenant-1", model_id, "speech2text", _model(root, model_id).upstream)

        async with httpx.AsyncClient() as client:
            checker = HealthChecker(client, Store([]), Router(), interval_seconds=300.0, timeout_seconds=10.0)
            results = [await checker.probe(target(*item)) for item in ((LIVE_ID, first), (BACKUP_ID, second), (FILE_ID, third), ("8" * 32, "http://127.0.0.1:9/v1"))]

    assert [(result.status, result.failure_class) for result in results[:3]] == [(HEALTHY, None), (UNHEALTHY, CREDENTIAL), (UNHEALTHY, MODEL_GONE)]
    assert results[3].status == UNHEALTHY and results[3].error_message
    # No audio was sent, so nothing was charged.
    assert [event["type"] for event in healthy.events] == ["session.update"] and healthy.models == ["gpt-live-transcribe"]


async def test_a_session_that_breaks_off_during_a_check_is_that_models_result_and_no_others():
    async def breaking(connection: ServerConnection) -> None:
        await connection.send(json.dumps({"type": "session.created", "session": {}}))
        connection.transport.abort()

    async def not_a_websocket(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 5\r\nconnection: close\r\n\r\nhello")
        await writer.drain()
        writer.close()

    page = await asyncio.start_server(not_a_websocket, "127.0.0.1", 0)
    async with page, listening(breaking) as broken, listening(Service()) as working:
        website = f"http://127.0.0.1:{page.sockets[0].getsockname()[1]}/v1"
        targets = [HealthTarget("tenant-1", model_id, "speech2text", _model(root, model_id).upstream) for model_id, root in ((LIVE_ID, broken), (BACKUP_ID, website), (FILE_ID, working))]
        store = Store(targets)
        async with httpx.AsyncClient() as client:
            await HealthChecker(client, store, Router(), interval_seconds=300.0, timeout_seconds=10.0).run_once()

    assert {result.model_id: result.status for result in store.recorded} == {LIVE_ID: UNHEALTHY, BACKUP_ID: UNHEALTHY, FILE_ID: HEALTHY}
