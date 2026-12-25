"""Data plane behaviour against a controlled upstream and an in-memory store."""

import asyncio
import contextlib
import dataclasses
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from api.model_gateway import clients, errors, loops
from api.model_gateway.affinity import Affinity
from api.model_gateway.app import create_app
from api.model_gateway.catalog import UpstreamTarget
from api.model_gateway.limits import TOKENS, USD, Limits, MemoryLimiter, Quota, QuotaUse, nano_usd
from api.model_gateway.pricing import ModelPrice, Rates
from api.model_gateway.relay import Relay
from api.model_gateway.store import Caller, KeyUsage, PublicModel, RequestLogEntry, ResolvedModel
from api.model_gateway.usage import UNAVAILABLE, SSEUsageTap
from api.model_gateway.web_search import SearchSettings
from common.app_config import ModelGatewayConfig
from tests.support.model_gateway import QUIET

CALLER_KEY = "Bearer caller-key"
AUTH = {"authorization": CALLER_KEY}
CHAT = "/v1/chat/completions"
_DELTA = b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}],"usage":null}\n\n'
_USAGE_ONLY = b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n'
_DONE = b"data: [DONE]\n\n"
_SSE = {"content-type": "text/event-stream"}
_TEXT = {"modality": "text->text", "input_modalities": ["text"], "output_modalities": ["text"]}


# Five seconds into a minute, on a Sunday in the middle of a month.
_FROZEN = datetime(2026, 11, 15, 10, 0, 5, tzinfo=UTC)
CHAT_ID = "a" * 32
EMBEDDING_ID = "b" * 32
RESTRICTED_ID = "c" * 32


class FakeStore:
    def __init__(self) -> None:
        self.caller = Caller(key_id="k" * 32, tenant_id="tenant-1", key_name="eval-runner", allow_all_models=False, allowed_model_ids=frozenset({CHAT_ID, EMBEDDING_ID}), tags={"purpose": "eval"})
        self.models = {
            "chat-default": ResolvedModel(CHAT_ID, "chat-default", "chat", UpstreamTarget(CHAT_ID, "VLLM", "qwen-upstream", "http://upstream.test/v1", "upstream-key")),
            "embed-default": ResolvedModel(EMBEDDING_ID, "embed-default", "embedding", UpstreamTarget(EMBEDDING_ID, "Xinference", "bge-upstream", "http://upstream.test/v1", "x")),
            "restricted": ResolvedModel(RESTRICTED_ID, "restricted", "chat", UpstreamTarget(RESTRICTED_ID, "VLLM", "other", "http://upstream.test/v1", "upstream-key")),
        }
        self.records: list[RequestLogEntry] = []
        # Names of the models that read images.
        self.vision: set[str] = set()
        # What else the model list says of a model: its paths, the day it is shut down.
        self.facts: dict[str, dict] = {}
        self.fail_record = False
        self.used_tokens = 0
        # What the key's calls cost so far, in billionths of a dollar.
        self.used_cost = 0
        # When the key's five-hour window opened, as the store remembers it; ``None`` while none is open.
        self.window_opened: datetime | None = None
        # The owner's search service; ``None`` while none is set up.
        self.search: SearchSettings | None = None

    async def authenticate(self, authorization: str | None) -> Caller:
        if authorization != CALLER_KEY:
            raise errors.invalid_api_key()
        return self.caller

    async def visible_models(self, caller: Caller) -> list[PublicModel]:
        return [
            PublicModel(model.name, 1700000000, endpoints=(model.model_type,), vision=model.name in self.vision, **self.facts.get(model.name, {}))
            for model in self.models.values()
            if not isinstance(model, list) and caller.may_use(model.model_id, "instance-1")
        ]

    async def resolve_deployments(self, caller: Caller, name: str, model_type: str) -> list[ResolvedModel]:
        found = self.models.get(name)
        if isinstance(found, list):
            return list(found)
        model = found
        if model is None:
            raise errors.model_not_found(name)
        if not caller.may_use(model.model_id, "instance-1"):
            raise errors.model_not_allowed(name)
        if model.model_type != model_type:
            raise errors.invalid_request("wrong endpoint", param="model", code="model_endpoint_mismatch")
        return [model]

    async def record(self, entry: RequestLogEntry) -> None:
        if self.fail_record:
            raise RuntimeError("log store is down")
        self.records.append(entry)

    async def quota_used_since(self, key_id: str, unit: str, since: datetime) -> int:
        return self.used_tokens if unit == TOKENS else self.used_cost

    async def usage_since(self, key_id: str, since: datetime) -> KeyUsage:
        return KeyUsage(requests=len(self.records), total_tokens=self.used_tokens)

    async def search_settings(self, caller: Caller) -> SearchSettings | None:
        return self.search

    async def open_quota_window(self, key_id: str, window: str, span: timedelta, now: datetime) -> datetime:
        if self.window_opened is None or not self.window_opened <= now < self.window_opened + span:
            self.window_opened = now
        return self.window_opened

    async def quota_uses(self, caller: Caller, now: datetime) -> list[QuotaUse]:
        uses = []
        for quota in caller.quotas:
            if quota.span is None:
                uses.append(QuotaUse(quota, await self.quota_used_since(caller.key_id, quota.unit, now), quota.period_end(now)))
            else:
                used = await self.quota_used_since(caller.key_id, quota.unit, now)
                uses.append(QuotaUse(quota, used, self.window_opened + quota.span) if self.window_opened is not None else QuotaUse(quota, 0, None))
        return uses


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], delay: float = 0.0) -> None:
        self._chunks, self._delay = chunks, delay

    async def __aiter__(self):
        for chunk in self._chunks:
            if self._delay:
                await asyncio.sleep(self._delay)
            yield chunk


class Gateway:
    """The data plane wired to one upstream handler; logs are read after shutdown."""

    def __init__(self, handler, *, limiter=None, frozen: bool = False, searcher=None, **settings) -> None:
        self.store = FakeStore()
        self.upstream_requests: list[httpx.Request] = []
        if frozen:
            # A limiter that reads the store's usage and windows, with its clock standing at ``_FROZEN``.
            limiter = MemoryLimiter(self.store.quota_used_since, window_start=self.store.open_quota_window, clock=lambda: _FROZEN)

        async def recording(request: httpx.Request) -> httpx.Response:
            self.upstream_requests.append(request)
            result = handler(request)
            return await result if asyncio.iscoroutine(result) else result

        self.app = create_app(store=self.store, transport=httpx.MockTransport(recording), config=ModelGatewayConfig(**{**QUIET, **settings}), limiter=limiter, searcher=searcher)

    def call(self, method: str, url: str, **kwargs) -> httpx.Response:
        # Leaving the context runs shutdown, which waits for stream log writes.
        with TestClient(self.app) as client:
            return client.request(method, url, **kwargs)

    def upstream_json(self) -> dict:
        return json.loads(self.upstream_requests[-1].content)

    def only_record(self) -> RequestLogEntry:
        assert len(self.store.records) == 1
        return self.store.records[0]


def _completion(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"id": "c1", "model": "qwen-upstream", "choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})


def _stream(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers=_SSE, stream=Chunks([_DELTA, _USAGE_ONLY, _DONE]))


def _error_code(response: httpx.Response) -> str:
    return response.json()["error"]["code"]


@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer wrong"}, {"authorization": "Basic caller-key"}])
def test_requests_without_a_valid_key_are_rejected_and_not_logged(headers):
    gateway = Gateway(_completion)

    response = gateway.call("POST", CHAT, headers=headers, json={"model": "chat-default", "messages": []})

    assert response.status_code == 401
    assert response.json()["error"] == {"message": "Incorrect API key provided.", "type": "invalid_request_error", "param": None, "code": "invalid_api_key"}
    assert response.headers["x-request-id"]
    assert gateway.upstream_requests == [] and gateway.store.records == []


def test_models_endpoint_lists_only_models_the_key_may_use():
    gateway = Gateway(_completion)
    gateway.store.facts = {"chat-default": {"paths": ("/v1/chat/completions", "/v1/responses"), "shutdown_date": "2027-02-26"}, "embed-default": {"paths": ("/v1/embeddings",)}}

    response = gateway.call("GET", "/v1/models", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {
        "object": "list",
        "data": [
            {
                "id": "chat-default",
                "object": "model",
                "created": 1700000000,
                "owned_by": "multirag",
                "shutdown_date": "2027-02-26",
                "architecture": _TEXT,
                "endpoints": ["/v1/chat/completions", "/v1/responses"],
            },
            {
                "id": "embed-default",
                "object": "model",
                "created": 1700000000,
                "owned_by": "multirag",
                # No day is announced, or none is known.
                "shutdown_date": None,
                "architecture": {"modality": "text->embeddings", "input_modalities": ["text"], "output_modalities": ["embeddings"]},
                "endpoints": ["/v1/embeddings"],
            },
        ],
    }


def test_models_endpoint_says_which_models_read_images():
    gateway = Gateway(_completion)
    gateway.store.vision = {"chat-default"}

    listed = {model["id"]: model["architecture"] for model in gateway.call("GET", "/v1/models", headers=AUTH).json()["data"]}

    assert listed["chat-default"] == {"modality": "text+image->text", "input_modalities": ["text", "image"], "output_modalities": ["text"]}


def test_image_parts_reach_the_upstream_untouched():
    gateway = Gateway(_completion)
    picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo=", "detail": "low"}}
    body = {"model": "chat-default", "messages": [{"role": "user", "content": [{"type": "text", "text": "what is this?"}, picture]}]}

    response = gateway.call("POST", CHAT, headers=AUTH, json=body)

    assert response.status_code == 200
    assert gateway.upstream_json() == {**body, "model": "qwen-upstream"}


def test_chat_request_is_forwarded_with_upstream_model_and_credential():
    gateway = Gateway(_completion)
    body = {"model": "chat-default", "messages": [{"role": "user", "content": "你好"}], "temperature": 0.2, "tools": [{"type": "function", "function": {"name": "f"}}], "user": "job-7"}

    response = gateway.call("POST", CHAT, headers=AUTH, json=body)

    upstream = gateway.upstream_requests[0]
    assert str(upstream.url) == "http://upstream.test/v1/chat/completions"
    assert upstream.headers["authorization"] == "Bearer upstream-key"
    assert gateway.upstream_json() == {**body, "model": "qwen-upstream"}
    assert response.status_code == 200
    assert response.content == _completion(upstream).content
    assert response.headers["x-request-id"] == upstream.headers["x-request-id"]


def test_completed_call_is_logged_with_reported_usage_and_no_body():
    gateway = Gateway(_completion)

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": [{"role": "user", "content": "secret prompt"}], "user": "job-7"})

    entry = gateway.only_record()
    assert entry.id == response.headers["x-request-id"]
    assert (entry.tenant_id, entry.key_id, entry.key_name, entry.tags) == ("tenant-1", "k" * 32, "eval-runner", {"purpose": "eval"})
    assert (entry.model, entry.upstream_model_id, entry.upstream_model_name) == ("chat-default", CHAT_ID, "qwen-upstream")
    assert (entry.endpoint, entry.stream, entry.status_code, entry.error_type, entry.end_user) == ("chat.completions", False, 200, None, "job-7")
    assert (entry.usage.prompt_tokens, entry.usage.completion_tokens, entry.usage.total_tokens, entry.usage.source) == (3, 2, 5, "reported")
    assert entry.started_at.tzinfo is not None and entry.duration_ms >= 0
    assert "secret prompt" not in repr(entry)


def test_response_without_usage_is_logged_as_unknown_not_zero():
    gateway = Gateway(lambda request: httpx.Response(200, json={"choices": []}))

    gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    entry = gateway.only_record()
    assert entry.usage is UNAVAILABLE and entry.usage.total_tokens is None


def test_stream_asks_upstream_for_usage_and_hides_the_extra_chunk():
    gateway = Gateway(_stream)

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": [], "stream": True})

    assert gateway.upstream_json()["stream_options"] == {"include_usage": True}
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content == _DELTA + _DONE
    entry = gateway.only_record()
    assert (entry.stream, entry.status_code, entry.error_type) == (True, 200, None)
    assert (entry.usage.total_tokens, entry.usage.source) == (5, "reported")
    assert entry.first_token_ms is not None


def test_stream_keeps_the_usage_chunk_the_caller_asked_for():
    gateway = Gateway(_stream)
    body = {"model": "chat-default", "messages": [], "stream": True, "stream_options": {"include_usage": True, "continuous_usage_stats": False}}

    response = gateway.call("POST", CHAT, headers=AUTH, json=body)

    assert gateway.upstream_json()["stream_options"] == {"include_usage": True, "continuous_usage_stats": False}
    assert response.content == _DELTA + _USAGE_ONLY + _DONE
    assert gateway.only_record().usage.total_tokens == 5


def test_embeddings_are_relayed_byte_for_byte_without_placeholder_credential():
    payload = b'{"object":"list","data":[{"index":0,"embedding":"AACAPwAAAEA="}],"usage":{"prompt_tokens":4,"total_tokens":4}}'
    gateway = Gateway(lambda request: httpx.Response(200, content=payload, headers={"content-type": "application/json"}))

    response = gateway.call("POST", "/v1/embeddings", headers=AUTH, json={"model": "embed-default", "input": ["a"], "encoding_format": "base64"})

    upstream = gateway.upstream_requests[0]
    assert str(upstream.url) == "http://upstream.test/v1/embeddings"
    assert "authorization" not in upstream.headers
    assert gateway.upstream_json() == {"model": "bge-upstream", "input": ["a"], "encoding_format": "base64"}
    assert response.content == payload
    entry = gateway.only_record()
    assert (entry.endpoint, entry.usage.prompt_tokens, entry.usage.completion_tokens, entry.usage.total_tokens) == ("embeddings", 4, None, 4)


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"model": "missing", "messages": []}, 404, "model_not_found"),
        ({"model": "restricted", "messages": []}, 403, "model_not_allowed"),
        ({"model": "embed-default", "messages": []}, 400, "model_endpoint_mismatch"),
        ({"messages": []}, 400, "missing_model"),
        ({"model": "  ", "messages": []}, 400, "missing_model"),
    ],
)
def test_rejected_requests_never_reach_upstream_and_are_logged(body, status, code):
    gateway = Gateway(_completion)

    response = gateway.call("POST", CHAT, headers=AUTH, json=body)

    assert (response.status_code, _error_code(response)) == (status, code)
    assert gateway.upstream_requests == []
    entry = gateway.only_record()
    assert (entry.status_code, entry.error_code) == (status, code)
    assert entry.usage is UNAVAILABLE


@pytest.mark.parametrize("content", [b"{not json", b"[1, 2]", b'"text"'])
def test_non_object_bodies_are_invalid_json(content):
    gateway = Gateway(_completion)

    response = gateway.call("POST", CHAT, headers={**AUTH, "content-type": "application/json"}, content=content)

    assert (response.status_code, _error_code(response)) == (400, "invalid_json")


def test_oversized_body_is_refused_before_forwarding():
    gateway = Gateway(_completion, max_request_bytes=64)

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": [{"role": "user", "content": "x" * 200}]})

    assert (response.status_code, _error_code(response)) == (413, "request_too_large")
    assert gateway.upstream_requests == []


@pytest.mark.parametrize("upstream_status", [401, 403])
def test_upstream_credential_failure_is_not_blamed_on_the_caller(upstream_status):
    gateway = Gateway(lambda request: httpx.Response(upstream_status, json={"error": {"message": "bad key", "code": "invalid_api_key"}}))

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert (response.status_code, _error_code(response)) == (502, "upstream_auth_error")
    assert "bad key" not in response.text
    assert gateway.only_record().error_code == "upstream_auth_error"


def test_upstream_client_error_is_relayed_as_is():
    upstream_body = {"error": {"message": "max_tokens is too large", "type": "invalid_request_error", "param": "max_tokens", "code": "context_length_exceeded"}}
    gateway = Gateway(lambda request: httpx.Response(400, json=upstream_body))

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert response.status_code == 400 and response.json() == upstream_body
    entry = gateway.only_record()
    assert (entry.status_code, entry.error_type, entry.error_code) == (400, "upstream_rejected", "context_length_exceeded")


def test_upstream_throttling_keeps_its_retry_hint():
    gateway = Gateway(lambda request: httpx.Response(429, json={"error": {"message": "busy"}}, headers={"retry-after": "3"}))

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert response.status_code == 429 and response.headers["retry-after"] == "3"


def test_upstream_server_error_becomes_bad_gateway():
    gateway = Gateway(lambda request: httpx.Response(500, text="Traceback (most recent call last): ..."))

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert (response.status_code, _error_code(response)) == (502, "upstream_error")
    assert "Traceback" not in response.text


def test_unreachable_upstream_becomes_bad_gateway():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    gateway = Gateway(refuse)

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert (response.status_code, _error_code(response)) == (502, "upstream_unreachable")
    assert gateway.only_record().status_code == 502


def test_slow_response_head_becomes_gateway_timeout():
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return _completion(request)

    gateway = Gateway(slow, first_response_timeout_seconds=0.05)

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert (response.status_code, _error_code(response)) == (504, "upstream_timeout")
    assert gateway.only_record().error_code == "upstream_timeout"


@pytest.mark.parametrize(("pause", "status"), [(0.0, 200), (1.5, 504)])
async def test_the_wait_for_an_answer_to_start_is_not_cut_short_by_the_limit_on_gaps_within_it(pause: float, status: int):
    """Over a real socket: an answer that is not streamed starts only when the model is done, later than any gap may last."""

    async def slow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        await asyncio.sleep(1.0)
        body = b'{"choices":[]}'
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n" % len(body))
        with contextlib.suppress(ConnectionError):
            await writer.drain()
            await asyncio.sleep(pause)
            writer.write(body)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(slow, "127.0.0.1", 0)
    store = FakeStore()
    target = dataclasses.replace(store.models["chat-default"].upstream, base_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1")
    store.models["chat-default"] = dataclasses.replace(store.models["chat-default"], upstream=target)
    app = create_app(store=store, config=ModelGatewayConfig(**{**QUIET, "stream_idle_timeout_seconds": 0.4, "first_response_timeout_seconds": 10}))
    async with server, app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        response = await client.post(CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert response.status_code == status


def test_stream_exceeding_the_total_time_ends_with_an_error_event():
    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks([_DELTA, _DELTA, _DELTA, _DONE], delay=0.1)), total_timeout_seconds=0.15)

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": [], "stream": True})

    events = [event for event in response.content.split(b"\n\n") if event]
    assert json.loads(events[-1][6:])["error"]["code"] == "upstream_timeout"
    assert _DONE.strip() not in events
    entry = gateway.only_record()
    assert (entry.status_code, entry.error_type, entry.error_code) == (200, "upstream_error", "upstream_timeout")
    assert entry.usage is UNAVAILABLE


def test_failed_log_write_does_not_change_the_response():
    gateway = Gateway(_completion)
    gateway.store.fail_record = True

    response = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert response.status_code == 200 and response.json()["id"] == "c1"


def test_unknown_urls_and_methods_use_the_error_envelope():
    gateway = Gateway(_completion)

    assert _error_code(gateway.call("GET", "/v1/unknown", headers=AUTH)) == "not_found"
    assert _error_code(gateway.call("GET", CHAT, headers=AUTH)) == "method_not_allowed"


def test_caller_cannot_redirect_the_request():
    gateway = Gateway(_completion)
    body = {"model": "chat-default", "messages": [], "base_url": "http://attacker.test", "api_key": "stolen", "provider": "other"}

    gateway.call("POST", CHAT, headers={**AUTH, "x-upstream-url": "http://attacker.test"}, json=body)

    upstream = gateway.upstream_requests[0]
    assert upstream.url.host == "upstream.test"
    assert upstream.headers["authorization"] == "Bearer upstream-key"
    assert "x-upstream-url" not in upstream.headers


async def test_client_disconnect_mid_stream_is_logged_as_closed():
    store = FakeStore()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks([_DELTA, _DELTA, _USAGE_ONLY, _DONE])))
    async with httpx.AsyncClient(transport=transport) as client:
        relay = Relay(client, store, ModelGatewayConfig(), MemoryLimiter())
        response = await client.send(client.build_request("POST", "http://upstream.test/v1/chat/completions"), stream=True)
        entry = RequestLogEntry(id="r" * 32, tenant_id="tenant-1", key_id="k" * 32, key_name="eval-runner", endpoint="chat.completions", started_at=datetime.now(UTC), stream=True)
        started = time.monotonic()
        stream = relay._stream(response, SSEUsageTap(hide_usage_only_chunk=True), entry, started, started + 60)

        assert await anext(stream) == _DELTA
        await stream.aclose()
        await relay.drain()

    assert response.is_closed
    assert (entry.status_code, entry.error_type) == (499, "client_closed")
    assert entry.usage is UNAVAILABLE
    assert store.records == [entry]


def _frozen_limiter(store: FakeStore | None = None) -> MemoryLimiter:
    """A limiter whose clock stays inside one minute, so windows never roll mid-test."""
    return MemoryLimiter(store.quota_used_since if store else None, clock=lambda: datetime(2026, 11, 15, 10, 0, 5, tzinfo=UTC))


def _limited(handler, **key_changes) -> Gateway:
    gateway = Gateway(handler, limiter=_frozen_limiter())
    gateway.store.caller = dataclasses.replace(gateway.store.caller, **key_changes)
    return gateway


_CHAT_BODY = {"model": "chat-default", "messages": []}


def test_request_rate_limit_refuses_without_calling_upstream_and_is_logged():
    gateway = _limited(_completion, limits=Limits(rpm=1))
    assert gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY).status_code == 200

    response = gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY)

    assert response.status_code == 429
    assert response.json()["error"] == {"message": "Rate limit reached for this API key: 1 requests per minute.", "type": "requests", "param": None, "code": "rate_limit_exceeded"}
    assert (response.headers["retry-after"], response.headers["x-ratelimit-limit-requests"], response.headers["x-ratelimit-remaining-requests"]) == ("55", "1", "0")
    assert response.headers["x-request-id"]
    assert len(gateway.upstream_requests) == 1
    assert [(record.status_code, record.error_code) for record in gateway.store.records] == [(200, None), (429, "rate_limit_exceeded")]


@pytest.mark.parametrize("stream", [False, True])
def test_token_rate_limit_counts_usage_reported_when_the_call_ends(stream):
    gateway = _limited(_stream if stream else _completion, limits=Limits(tpm=5))
    body = {**_CHAT_BODY, "stream": stream}
    # The upstream reports 5 tokens: the first call is admitted and uses the whole minute's budget.
    assert gateway.call("POST", CHAT, headers=AUTH, json=body).status_code == 200

    response = gateway.call("POST", CHAT, headers=AUTH, json=body)

    assert (response.status_code, response.json()["error"]["type"], _error_code(response)) == (429, "tokens", "rate_limit_exceeded")
    assert response.headers["x-ratelimit-limit-tokens"] == "5"
    assert len(gateway.upstream_requests) == 1


def _server_error(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, text="boom")


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize("handler", [_completion, _stream, _server_error, _refuse_connection], ids=["completed", "stream", "upstream-error", "unreachable"])
def test_concurrency_slot_is_released_however_the_call_ends(handler):
    gateway = _limited(handler, limits=Limits(max_parallel=1))

    for _ in range(3):
        gateway.call("POST", CHAT, headers=AUTH, json={**_CHAT_BODY, "stream": handler is _stream})

    assert len(gateway.upstream_requests) == 3
    assert all(record.error_code != "concurrency_limit_exceeded" for record in gateway.store.records)


def test_model_limit_applies_to_every_key_of_that_model():
    gateway = Gateway(_completion, limiter=_frozen_limiter())
    gateway.store.models["chat-default"] = dataclasses.replace(gateway.store.models["chat-default"], limits=Limits(rpm=1))
    assert gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY).status_code == 200

    response = gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY)

    assert response.status_code == 429
    assert response.json()["error"]["message"] == "Rate limit reached for the model 'chat-default': 1 requests per minute."
    # Another model of the same key is unaffected.
    assert gateway.call("POST", "/v1/embeddings", headers=AUTH, json={"model": "embed-default", "input": "a"}).status_code == 200


def test_spent_quota_refuses_with_no_retry_hint():
    gateway = Gateway(_completion, frozen=True)
    gateway.store.used_tokens = 100
    gateway.store.caller = dataclasses.replace(gateway.store.caller, quotas=(Quota(100, "day"),))

    response = gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY)

    assert (response.status_code, response.json()["error"]["type"], _error_code(response)) == (429, "usage_limit_reached", "insufficient_quota")
    # The limiter's clock stands at 2026-11-15 10:00:05; the day is over at midnight.
    assert response.json()["error"]["resets_at"] == int(datetime(2026, 11, 16, tzinfo=UTC).timestamp())
    assert "retry-after" not in response.headers and not [name for name in response.headers if name.startswith("x-codex")]
    assert gateway.upstream_requests == []
    assert gateway.only_record().error_code == "insufficient_quota"


_CODEX = {**AUTH, "user-agent": "codex_exec/0.172.0 (Windows 10.0.22631; x86_64) unknown"}


def test_codex_is_told_where_the_keys_quotas_stand_in_the_headers_it_shows_limits_from():
    gateway = Gateway(_completion, frozen=True)
    gateway.store.used_tokens = 30
    gateway.store.caller = dataclasses.replace(gateway.store.caller, quotas=(Quota(40, "5h"), Quota(120, "week")))

    answered = gateway.call("POST", CHAT, headers=_CODEX, json=_CHAT_BODY)
    another = gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY)
    refused = gateway.call("POST", CHAT, headers=_CODEX, json=_CHAT_BODY)

    # The five-hour window opened with the first call, at the limiter's 10:00:05; 2026-11-15 is a Sunday.
    assert {name: value for name, value in answered.headers.items() if name.startswith("x-codex")} == {
        "x-codex-primary-used-percent": "75.0",
        "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-at": str(int(datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC).timestamp())),
        "x-codex-secondary-used-percent": "25.0",
        "x-codex-secondary-window-minutes": "10080",
        "x-codex-secondary-reset-at": str(int(datetime(2026, 11, 16, tzinfo=UTC).timestamp())),
    }
    # Nobody else reads them.
    assert another.status_code == 200 and not [name for name in another.headers if name.startswith("x-codex")]
    # Two calls of 5 tokens later the five hours' 40 are used: the refusal names the reset Codex words its message from.
    assert (refused.status_code, refused.json()["error"]["type"], refused.json()["error"]["resets_at"]) == (429, "usage_limit_reached", int(datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC).timestamp()))
    assert (refused.headers["x-codex-primary-used-percent"], refused.headers["x-codex-secondary-used-percent"]) == ("100.0", "33.3")


def test_quota_counts_tokens_of_calls_made_through_this_process():
    gateway = Gateway(_completion)
    gateway.store.caller = dataclasses.replace(gateway.store.caller, quotas=(Quota(8, "day"),))

    statuses = [gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY).status_code for _ in range(3)]

    # 5 tokens per call against a quota of 8: the second call crosses it, the third is refused.
    assert statuses == [200, 200, 429]


def test_requests_without_limits_never_touch_the_limiter():
    class Untouchable:
        async def admit(self, request_id, subjects) -> None:
            raise AssertionError("limiter must not be consulted")

        async def settle(self, request_id, subjects, tokens, cost=None) -> None:
            raise AssertionError("limiter must not be consulted")

    gateway = Gateway(_completion, limiter=Untouchable())

    assert gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY).status_code == 200
    assert gateway.call("POST", CHAT, headers=AUTH, json={"model": "missing", "messages": []}).status_code == 404


def test_failing_limiter_settlement_does_not_change_the_response():
    class BrokenSettle(MemoryLimiter):
        async def settle(self, request_id, subjects, tokens, cost=None) -> None:
            raise RuntimeError("settlement failed")

    gateway = Gateway(_completion, limiter=BrokenSettle())
    gateway.store.caller = dataclasses.replace(gateway.store.caller, limits=Limits(rpm=10))

    assert gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY).status_code == 200
    assert gateway.only_record().status_code == 200


async def _streamed_entry(chunks: list[bytes], take: int) -> tuple[RequestLogEntry, httpx.Response]:
    """Drive the stream generator, take ``take`` chunks, then hang up like a real client."""
    store = FakeStore()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks(chunks)))
    async with httpx.AsyncClient(transport=transport) as client:
        relay = Relay(client, store, ModelGatewayConfig(), MemoryLimiter())
        response = await client.send(client.build_request("POST", "http://upstream.test/v1/chat/completions"), stream=True)
        entry = RequestLogEntry(id="r" * 32, tenant_id="tenant-1", key_id="k" * 32, key_name="eval-runner", endpoint="chat.completions", started_at=datetime.now(UTC), stream=True)
        started = time.monotonic()
        stream = relay._stream(response, SSEUsageTap(hide_usage_only_chunk=True), entry, started, started + 60)
        for _ in range(take):
            await anext(stream)
        await stream.aclose()
        await relay.drain()
    assert store.records == [entry]
    return entry, response


async def test_caller_hanging_up_right_after_done_is_a_completed_call():
    # SDKs close the connection as soon as they read [DONE]; the upstream here
    # would keep sending, as some servers hold the connection open.
    entry, response = await _streamed_entry([_DELTA, _USAGE_ONLY, _DONE, b": keep-alive\n\n"], take=2)

    assert (entry.status_code, entry.error_type, entry.error_code) == (200, None, None)
    assert (entry.usage.total_tokens, entry.usage.source) == (5, "reported")
    assert response.is_closed


async def test_stream_is_not_read_past_its_terminator():
    served: list[bytes] = []

    class Counting(Chunks):
        async def __aiter__(self):
            async for chunk in super().__aiter__():
                served.append(chunk)
                yield chunk

    store = FakeStore()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, headers=_SSE, stream=Counting([_DELTA, _DONE, _DELTA, _DELTA])))
    async with httpx.AsyncClient(transport=transport) as client:
        relay = Relay(client, store, ModelGatewayConfig(), MemoryLimiter())
        response = await client.send(client.build_request("POST", "http://upstream.test/v1/chat/completions"), stream=True)
        entry = RequestLogEntry(id="r" * 32, tenant_id="tenant-1", key_id="k" * 32, key_name="eval-runner", endpoint="chat.completions", started_at=datetime.now(UTC), stream=True)
        started = time.monotonic()
        forwarded = [chunk async for chunk in relay._stream(response, SSEUsageTap(hide_usage_only_chunk=True), entry, started, started + 60)]
        await relay.drain()

    assert forwarded == [_DELTA, _DONE]
    assert served == [_DELTA, _DONE]
    assert (entry.status_code, entry.error_type) == (200, None)


# --- refusals that asking again cannot cure ----------------------------------

_NOW = datetime(2026, 12, 3, 9, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    "refusal",
    [
        errors.invalid_api_key(),
        errors.api_key_disabled(),
        errors.api_key_expired(),
        errors.invalid_request("The request body is not valid JSON.", code="invalid_json"),
        errors.request_too_large(1024),
        errors.model_not_allowed("qwen-max"),
        errors.model_not_found("qwen-max"),
        errors.model_unavailable("qwen-max"),
        errors.upstream_auth_error(),
        errors.insufficient_quota("1000 tokens", "month", Quota(1000, "month").period_end(_NOW), _NOW),
        errors.not_found(),
        errors.method_not_allowed(),
    ],
    ids=lambda refusal: refusal.code,
)
def test_a_refusal_only_a_change_can_cure_tells_the_sdks_not_to_ask_again(refusal: errors.GatewayError):
    assert refusal.headers["x-should-retry"] == "false"


@pytest.mark.parametrize(
    "refusal",
    [
        errors.rate_limit_exceeded("this API key", "requests", 60, 12),
        errors.concurrency_limit_exceeded("this API key", 4),
        errors.upstream_error(500),
        errors.upstream_unreachable(),
        errors.upstream_timeout(),
        errors.internal_error(),
    ],
    ids=lambda refusal: refusal.code,
)
def test_what_may_pass_by_itself_is_left_to_the_callers_own_retries(refusal: errors.GatewayError):
    assert "x-should-retry" not in refusal.headers
    # A limit says how long to wait; the header is the same on every call of the minute.
    assert ("retry-after" in refusal.headers) == (refusal.status_code == 429)


def test_a_spent_quota_says_when_it_starts_over():
    monthly = errors.insufficient_quota("1000 tokens", "month", Quota(1000, "month").period_end(_NOW), _NOW)
    daily = errors.insufficient_quota("1000 tokens", "day", Quota(1000, "day").period_end(_NOW))
    rolling = errors.insufficient_quota("1000 tokens", "5h", _NOW + timedelta(minutes=40, seconds=1), _NOW)

    # The wait comes first, in its two largest units: a time in UTC alone leaves the reader to do the sum.
    assert monthly.message.startswith("This API key has used its quota of 1000 tokens for the current month. The quota starts over in 28 d ")
    assert monthly.message.endswith(", at 2027-01-01 00:00 UTC.")
    assert daily.message.endswith("The quota starts over at 2026-12-04 00:00 UTC.")
    assert rolling.message.startswith("This API key has used its quota of 1000 tokens every 5 hours. The quota starts over in 41 min, at ")
    assert [error.body()["error"]["resets_at"] for error in (monthly, rolling)] == [int(datetime(2027, 1, 1, tzinfo=UTC).timestamp()), int((_NOW + timedelta(minutes=40, seconds=1)).timestamp())]
    assert Quota(1, "month").period_end(datetime(2027, 1, 31, 23, 59, tzinfo=UTC)) == datetime(2027, 2, 1, tzinfo=UTC)


@pytest.mark.parametrize(("path", "headers"), [(CHAT, AUTH), ("/v1/messages", {"x-api-key": "caller-key", "anthropic-version": "2023-06-01"}), ("/v1/responses", AUTH)])
def test_the_no_retry_header_reaches_the_caller_on_every_api(path: str, headers: dict[str, str]):
    gateway = Gateway(_completion)

    unknown = gateway.call("POST", path, headers=headers, json={"model": "no-such-model", "max_tokens": 8, "messages": [], "input": "hi"})
    anonymous = gateway.call("POST", path, json={"model": "chat-default", "max_tokens": 8, "messages": [], "input": "hi"})

    assert (unknown.status_code, unknown.headers["x-should-retry"]) == (404, "false")
    assert (anonymous.status_code, anonymous.headers["x-should-retry"]) == (401, "false")
    # What to do next is in the message, in whichever envelope the API speaks.
    assert "GET /v1/models lists the models this key can call." in unknown.json()["error"]["message"]


def test_an_upstream_that_fails_is_still_worth_asking_again():
    gateway = Gateway(lambda request: httpx.Response(500, json={"error": {"message": "boom"}}))

    failed = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert failed.status_code == 502 and "x-should-retry" not in failed.headers


def test_an_upstream_that_rejects_the_gateways_own_key_is_not():
    gateway = Gateway(lambda request: httpx.Response(401, json={"error": {"message": "bad key"}}))

    refused = gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": []})

    assert (refused.status_code, refused.headers["x-should-retry"], refused.json()["error"]["code"]) == (502, "false", "upstream_auth_error")
    assert "Your API key is fine" in refused.json()["error"]["message"]


# --- several deployments of one name ----------------------------------------

BACKUP_ID = "d" * 32
THIRD_ID = "e" * 32


def _deployment(model_id: str, host: str, upstream_name: str = "qwen-upstream", **extra) -> ResolvedModel:
    return ResolvedModel(model_id, "chat-default", "chat", UpstreamTarget(model_id, "VLLM", upstream_name, f"http://{host}/v1", "upstream-key"), **extra)


def _pooled(responses: dict[str, object], *, hosts: tuple[str, ...] = ("primary.test", "backup.test"), limiter=None, **settings) -> Gateway:
    """A gateway whose ``chat-default`` has one deployment per host, tried in the order given."""

    def handler(request: httpx.Request) -> httpx.Response:
        answer = responses[request.url.host]
        if isinstance(answer, Exception):
            raise answer
        return answer(request) if callable(answer) else httpx.Response(answer, json={"error": {"message": "upstream says no", "code": "nope"}})

    gateway = Gateway(handler, limiter=limiter, **settings)
    ids = (CHAT_ID, BACKUP_ID, THIRD_ID)
    gateway.store.caller = dataclasses.replace(gateway.store.caller, allowed_model_ids=frozenset(ids))
    gateway.store.models["chat-default"] = [_deployment(ids[index], host, order=index + 1) for index, host in enumerate(hosts)]
    return gateway


def _chat(gateway: Gateway, **body) -> httpx.Response:
    return gateway.call("POST", CHAT, headers=AUTH, json={"model": "chat-default", "messages": [], **body})


def _hosts(gateway: Gateway) -> list[str]:
    return [request.url.host for request in gateway.upstream_requests]


@pytest.mark.parametrize("failure", [500, 503, 429, 401, 403, 404, 408, httpx.ConnectError("refused")])
def test_a_failed_deployment_hands_the_call_to_the_next_one(failure):
    gateway = _pooled({"primary.test": failure, "backup.test": _completion})

    response = _chat(gateway)

    assert response.status_code == 200 and response.json()["id"] == "c1"
    assert _hosts(gateway) == ["primary.test", "backup.test"]
    record = gateway.only_record()
    # The call is logged, priced and counted under the deployment that answered.
    assert (record.status_code, record.error_type, record.upstream_model_id) == (200, None, BACKUP_ID)
    assert [(attempt.model_id, attempt.status_code < 400) for attempt in record.attempts] == [(CHAT_ID, False), (BACKUP_ID, True)]
    assert record.usage.total_tokens == 5


def test_a_request_the_upstream_rejects_is_not_tried_elsewhere():
    gateway = _pooled({"primary.test": 400, "backup.test": _completion})

    response = _chat(gateway)

    assert response.status_code == 400 and response.json()["error"]["message"] == "upstream says no"
    assert _hosts(gateway) == ["primary.test"]
    assert gateway.only_record().error_type == "upstream_rejected"


def test_when_every_deployment_fails_the_last_answer_is_the_answer():
    gateway = _pooled({"primary.test": 500, "backup.test": 429})

    response = _chat(gateway)

    assert response.status_code == 429 and response.json()["error"]["message"] == "upstream says no"
    record = gateway.only_record()
    assert [attempt.status_code for attempt in record.attempts] == [500, 429]
    assert record.upstream_model_id == BACKUP_ID


def test_a_request_calls_no_more_deployments_than_its_retries_allow():
    hosts = ("primary.test", "backup.test", "third.test")
    answers = {"primary.test": 500, "backup.test": 500, "third.test": _completion}

    assert _chat(_pooled(answers, hosts=hosts)).status_code == 200
    limited = _pooled(answers, hosts=hosts, num_retries=1)
    assert _chat(limited).status_code == 502
    assert _hosts(limited) == ["primary.test", "backup.test"]
    single = _pooled(answers, hosts=hosts, num_retries=0)
    assert _chat(single).status_code == 502
    assert _hosts(single) == ["primary.test"]


def test_a_stream_fails_over_before_anything_was_sent():
    gateway = _pooled({"primary.test": 503, "backup.test": _stream})

    response = _chat(gateway, stream=True)

    assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
    assert '"error"' not in response.text
    record = gateway.only_record()
    assert (record.upstream_model_id, record.usage.total_tokens, len(record.attempts)) == (BACKUP_ID, 5, 2)


def test_each_deployment_is_called_by_its_own_upstream_name_and_address():
    gateway = _pooled({"primary.test": 500, "backup.test": _completion})
    gateway.store.models["chat-default"][1] = _deployment(BACKUP_ID, "backup.test", "qwen-on-backup", order=2)

    _chat(gateway)

    assert [json.loads(request.content)["model"] for request in gateway.upstream_requests] == ["qwen-upstream", "qwen-on-backup"]
    assert gateway.only_record().upstream_model_name == "qwen-on-backup"


def test_a_rate_limited_deployment_rests_and_later_calls_skip_it():
    gateway = _pooled({"primary.test": 429, "backup.test": _completion})

    with TestClient(gateway.app) as client:
        for _ in range(3):
            assert client.post(CHAT, headers=AUTH, json={"model": "chat-default", "messages": []}).status_code == 200

    # Only the first call met the resting deployment.
    assert _hosts(gateway) == ["primary.test", "backup.test", "backup.test", "backup.test"]
    assert [len(record.attempts) for record in gateway.store.records] == [2, 1, 1]


def test_a_deployment_at_its_own_limit_is_passed_over_without_a_call():
    gateway = _pooled({"primary.test": _completion, "backup.test": _completion}, limiter=_frozen_limiter())
    gateway.store.models["chat-default"][0] = _deployment(CHAT_ID, "primary.test", order=1, limits=Limits(rpm=1))

    with TestClient(gateway.app) as client:
        for _ in range(2):
            assert client.post(CHAT, headers=AUTH, json={"model": "chat-default", "messages": []}).status_code == 200

    assert _hosts(gateway) == ["primary.test", "backup.test"]
    second = gateway.store.records[1]
    assert [(attempt.model_id, attempt.status_code, attempt.error_code) for attempt in second.attempts] == [(CHAT_ID, 429, "rate_limit_exceeded"), (BACKUP_ID, 200, None)]


def test_a_failed_deployment_gives_its_concurrency_slot_back():
    gateway = _pooled({"primary.test": 500, "backup.test": _completion}, limiter=_frozen_limiter(), cooldown_time_seconds=0)
    gateway.store.models["chat-default"][0] = _deployment(CHAT_ID, "primary.test", order=1, limits=Limits(max_parallel=1))

    with TestClient(gateway.app) as client:
        for _ in range(3):
            assert client.post(CHAT, headers=AUTH, json={"model": "chat-default", "messages": []}).status_code == 200

    # The slot was free again each time, so the first deployment was tried on every call.
    assert _hosts(gateway) == ["primary.test", "backup.test"] * 3


# --- a connection that points back at the gateway ---------------------------

SELF_HOST = "gateway.test"


def _looping() -> Gateway:
    """A gateway whose first ``chat-default`` deployment has the gateway itself as its upstream, with a key of its own."""
    holder: list[Gateway] = []

    async def reenter(request: httpx.Request) -> httpx.Response:
        if len(holder[0].upstream_requests) > 10:
            # Without loop detection this would go on until the process is out of sockets; end it so the test can fail.
            return httpx.Response(500, json={"error": {"message": "the call keeps re-entering the gateway"}})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=holder[0].app), base_url=f"http://{SELF_HOST}") as inner:
            answer = await inner.post(request.url.path, content=request.content, headers=dict(request.headers))
        return httpx.Response(answer.status_code, headers={"content-type": answer.headers["content-type"]}, content=answer.content)

    gateway = _pooled({SELF_HOST: reenter, "backup.test": _completion}, hosts=(SELF_HOST, "backup.test"))
    holder.append(gateway)
    itself = UpstreamTarget(CHAT_ID, "OpenAI-API-Compatible", "chat-default", f"http://{SELF_HOST}/v1", "caller-key")
    gateway.store.models["chat-default"][0] = ResolvedModel(CHAT_ID, "chat-default", "chat", itself, order=1)
    return gateway


def test_a_call_that_comes_back_in_is_not_routed_to_the_same_deployment_again():
    gateway = _looping()

    response = _chat(gateway)

    assert response.status_code == 200 and response.json()["id"] == "c1"
    # Once into the gateway itself, and from there to the deployment that is a model service.
    assert _hosts(gateway) == [SELF_HOST, "backup.test"]
    first, second = (request.headers[loops.VISITED_HEADER].split(",") for request in gateway.upstream_requests)
    assert first == [loops.mark(CHAT_ID)] and set(second) == {loops.mark(CHAT_ID), loops.mark(BACKUP_ID)}
    inner, outer = gateway.store.records
    assert (inner.upstream_model_id, inner.status_code, outer.upstream_model_id, outer.status_code) == (BACKUP_ID, 200, CHAT_ID, 200)


def test_a_name_only_the_gateway_itself_serves_is_refused_when_the_call_comes_back_in():
    gateway = _looping()
    del gateway.store.models["chat-default"][1]

    response = _chat(gateway)

    # To the caller it is a model service that failed; the log of the second pass says why.
    assert response.status_code == 502 and _error_code(response) == "upstream_error"
    assert _hosts(gateway) == [SELF_HOST]
    inner, outer = gateway.store.records
    assert (inner.status_code, inner.error_code, outer.status_code) == (508, "loop_detected", 502)


def test_a_call_that_passed_more_deployments_than_a_chain_can_have_is_refused():
    gateway = Gateway(_completion)
    marks = ",".join(f"{index:016x}" for index in range(33))

    response = gateway.call("POST", CHAT, headers={**AUTH, loops.VISITED_HEADER: marks}, json={"model": "chat-default", "messages": []})

    assert response.status_code == 508 and _error_code(response) == "loop_detected"
    assert gateway.upstream_requests == []


def test_a_call_that_passed_other_deployments_is_served_and_keeps_their_marks():
    gateway = Gateway(_completion)
    elsewhere = loops.mark("a model of another gateway")

    response = gateway.call("POST", CHAT, headers={**AUTH, loops.VISITED_HEADER: f"not a mark, {elsewhere}"}, json={"model": "chat-default", "messages": []})

    assert response.status_code == 200
    assert set(gateway.upstream_requests[0].headers[loops.VISITED_HEADER].split(",")) == {elsewhere, loops.mark(CHAT_ID)}


class SharedCooldowns:
    """Stands in for the Redis board two gateway processes read and write."""

    def __init__(self) -> None:
        self.marked: dict[str, float] = {}

    async def mark(self, model_id: str, seconds: float) -> None:
        self.marked[model_id] = seconds

    async def resting(self, model_ids: list[str]) -> set[str]:
        return {model_id for model_id in model_ids if model_id in self.marked}


def _process(board: SharedCooldowns, answers: dict[str, object]) -> Gateway:
    gateway = _pooled(answers)
    original = gateway.app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def with_board(app):
        async with original(app):
            app.state.relay._cooldowns = board
            yield

    gateway.app.router.lifespan_context = with_board
    return gateway


def test_a_deployment_one_process_rested_is_skipped_by_another():
    board = SharedCooldowns()
    first = _process(board, {"primary.test": 429, "backup.test": _completion})
    second = _process(board, {"primary.test": 429, "backup.test": _completion})

    assert _chat(first).status_code == 200
    assert board.marked == {CHAT_ID: 5.0}
    assert _chat(second).status_code == 200

    # The second process never met the failing deployment.
    assert _hosts(second) == ["backup.test"]
    assert [len(record.attempts) for record in second.store.records] == [1]


# --- a conversation stays with the deployment that answered it ---------------

_SESSION = {**AUTH, "session-id": "0193f2aa-session-one"}


def _balanced(answers: dict[str, object] | None = None, **settings) -> Gateway:
    """``chat-default`` on two deployments of equal standing: chance decides between them, or the conversation."""
    gateway = _pooled(answers or {"primary.test": _completion, "backup.test": _completion}, **settings)
    gateway.store.models["chat-default"] = [_deployment(CHAT_ID, "primary.test"), _deployment(BACKUP_ID, "backup.test")]
    return gateway


def _calls(gateway: Gateway, count: int, headers: dict[str, str] = AUTH, **body) -> list[str]:
    """The hosts ``count`` calls of one process reached, in order."""
    with TestClient(gateway.app) as client:
        for _ in range(count):
            assert client.post(CHAT, headers=headers, json={"model": "chat-default", "messages": [], **body}).status_code == 200
    return _hosts(gateway)


def test_single_requests_are_spread_over_the_deployments():
    assert set(_calls(_balanced(), 40)) == {"primary.test", "backup.test"}


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        # The client's own session.
        (_SESSION, {}),
        ({**AUTH, "x-claude-code-session-id": "5f0c7c1e-claude"}, {}),
        # OpenAI's name for requests that share a prefix.
        (AUTH, {"prompt_cache_key": "thread-42"}),
        # Neither: a request that continues a conversation is known by how the conversation began.
        (AUTH, {"messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}, {"role": "user", "content": "more"}]}),
    ],
)
def test_a_conversation_stays_with_the_deployment_that_answered_it(headers: dict[str, str], body: dict):
    hosts = _calls(_balanced(), 20, headers, **body)

    assert len(set(hosts)) == 1


def test_conversations_are_told_apart():
    gateway = _balanced()
    with TestClient(gateway.app) as client:
        for index in range(40):
            for _ in range(2):
                client.post(CHAT, headers={**AUTH, "session-id": f"session-{index}"}, json={"model": "chat-default", "messages": []})
    hosts = _hosts(gateway)

    # Each conversation kept its deployment, and between them they used both.
    assert all(hosts[index] == hosts[index + 1] for index in range(0, 80, 2))
    assert set(hosts) == {"primary.test", "backup.test"}


def test_a_conversation_whose_deployment_fails_moves_and_stays_where_it_was_answered():
    answers: dict[str, object] = {"primary.test": _completion, "backup.test": _completion}
    gateway = _balanced(answers, cooldown_time_seconds=0)
    with TestClient(gateway.app) as client:
        call = lambda: client.post(CHAT, headers=_SESSION, json={"model": "chat-default", "messages": []})
        assert call().status_code == 200
        first = _hosts(gateway)[0]
        other = "backup.test" if first == "primary.test" else "primary.test"
        answers[first] = 503
        assert call().status_code == 200
        answers[first] = _completion
        for _ in range(10):
            assert call().status_code == 200

    # It asked its own deployment first, was answered by the other, and did not go back.
    assert _hosts(gateway) == [first, first, other] + [other] * 10


def test_order_outranks_the_conversation():
    answers: dict[str, object] = {"primary.test": 503, "backup.test": _completion}
    gateway = _pooled(answers, cooldown_time_seconds=0)
    with TestClient(gateway.app) as client:
        call = lambda: client.post(CHAT, headers=_SESSION, json={"model": "chat-default", "messages": []})
        assert call().status_code == 200
        answers["primary.test"] = _completion
        assert call().status_code == 200

    # The fallback answered the first call; with the preferred tier healthy again, the conversation returns to it.
    assert _hosts(gateway) == ["primary.test", "backup.test", "primary.test"]


def test_affinity_can_be_switched_off():
    assert set(_calls(_balanced(session_affinity_seconds=0), 40, _SESSION)) == {"primary.test", "backup.test"}


class SharedConversations:
    """Stands in for the Redis record two gateway processes read and write."""

    def __init__(self) -> None:
        self.kept: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.kept.get(key)

    async def put(self, key: str, model_id: str, seconds: float) -> None:
        self.kept[key] = model_id


def test_another_process_finds_the_deployment_a_conversation_stays_with():
    board = SharedConversations()

    def process() -> Gateway:
        gateway = _balanced()
        original = gateway.app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def with_board(app):
            async with original(app):
                app.state.relay._affinity = Affinity(seconds=3600.0, shared=board)
                yield

        gateway.app.router.lifespan_context = with_board
        return gateway

    first = _calls(process(), 1, _SESSION)[0]
    assert len(board.kept) == 1

    for _ in range(8):
        assert _calls(process(), 1, _SESSION) == [first]


# --- /v1/messages: Anthropic's Messages API over the same chat models ---------

MESSAGES = "/v1/messages"
_HELLO = {"model": "chat-default", "max_tokens": 64, "system": "be brief", "messages": [{"role": "user", "content": "hi"}]}
_FINISH = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":null}\n\n'


def _events(response: httpx.Response) -> list[dict]:
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]


def test_a_messages_request_reaches_the_upstream_as_a_chat_completion_and_comes_back_as_a_message():
    gateway = Gateway(_completion)

    response = gateway.call("POST", MESSAGES, headers={"x-api-key": "caller-key", "anthropic-version": "2023-06-01"}, json=_HELLO)

    assert response.status_code == 200
    message = response.json()
    assert (message["type"], message["role"], message["stop_reason"]) == ("message", "assistant", "end_turn")
    assert message["content"] == [{"type": "text", "text": "hi"}]
    assert message["usage"] == {"input_tokens": 3, "output_tokens": 2, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    assert message["id"].startswith("msg_") and message["model"] == "chat-default"
    sent = gateway.upstream_json()
    assert str(gateway.upstream_requests[-1].url) == "http://upstream.test/v1/chat/completions"
    assert sent["model"] == "qwen-upstream" and sent["max_tokens"] == 64
    assert sent["messages"] == [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]
    record = gateway.only_record()
    assert (record.endpoint, record.model, record.status_code, record.usage.total_tokens) == ("messages", "chat-default", 200, 5)


def test_a_streamed_messages_request_is_answered_in_anthropic_events():
    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks([_DELTA, _FINISH, _USAGE_ONLY, _DONE])))

    response = gateway.call("POST", MESSAGES, headers=AUTH, json={**_HELLO, "stream": True})

    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    events = _events(response)
    assert [event["type"] for event in events] == ["message_start", "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop"]
    assert events[2]["delta"] == {"type": "text_delta", "text": "hi"}
    assert (events[4]["delta"]["stop_reason"], events[4]["usage"]["input_tokens"], events[4]["usage"]["output_tokens"]) == ("end_turn", 3, 2)
    # Every event is named, as Anthropic's SDKs expect.
    assert response.text.count("event: ") == len(events) and "[DONE]" not in response.text
    # The gateway asked the upstream for usage on the caller's behalf.
    assert gateway.upstream_json()["stream_options"] == {"include_usage": True}
    record = gateway.only_record()
    assert (record.stream, record.usage.total_tokens, record.first_token_ms is not None) == (True, 5, True)


def test_tools_are_translated_both_ways():
    def tool_call(request: httpx.Request) -> httpx.Response:
        call = {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}}
        return httpx.Response(
            200, json={"id": "c1", "model": "qwen-upstream", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [call]}}]}
        )

    gateway = Gateway(tool_call)
    tools = [{"name": "get_weather", "description": "weather", "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}]

    response = gateway.call("POST", MESSAGES, headers=AUTH, json={**_HELLO, "tools": tools})

    assert gateway.upstream_json()["tools"][0]["function"]["name"] == "get_weather"
    message = response.json()
    assert message["stop_reason"] == "tool_use"
    assert [(block["type"], block.get("name"), block.get("input")) for block in message["content"]] == [("tool_use", "get_weather", {"city": "Paris"})]


@pytest.mark.parametrize(
    ("headers", "body", "status", "kind"),
    [
        ({}, _HELLO, 401, "authentication_error"),
        (AUTH, {**_HELLO, "model": "gpt-4o"}, 404, "not_found_error"),
        (AUTH, {**_HELLO, "model": "restricted"}, 403, "permission_error"),
        (AUTH, {"model": "chat-default", "max_tokens": 8, "messages": []}, 400, "invalid_request_error"),
    ],
    ids=["no-key", "unknown-model", "model-not-allowed", "no-messages"],
)
def test_messages_errors_use_anthropics_envelope(headers, body, status, kind):
    gateway = Gateway(_completion)

    response = gateway.call("POST", MESSAGES, headers=headers, json=body)

    assert response.status_code == status
    assert response.json()["type"] == "error" and response.json()["error"]["type"] == kind
    assert response.json()["error"]["message"] and response.headers["x-request-id"]
    assert gateway.upstream_requests == []


def test_an_upstream_refusal_of_a_messages_request_keeps_its_message():
    gateway = Gateway(lambda request: httpx.Response(400, json={"error": {"message": "max_tokens is too large", "code": "bad"}}))

    response = gateway.call("POST", MESSAGES, headers=AUTH, json=_HELLO)

    assert response.status_code == 400
    assert response.json() == {"type": "error", "error": {"type": "invalid_request_error", "message": "max_tokens is too large"}, "request_id": response.headers["request-id"]}
    assert gateway.only_record().error_type == "upstream_rejected"


def test_a_messages_call_fails_over_like_any_other():
    gateway = _pooled({"primary.test": 503, "backup.test": _completion})

    response = gateway.call("POST", MESSAGES, headers=AUTH, json=_HELLO)

    assert response.status_code == 200 and response.json()["content"] == [{"type": "text", "text": "hi"}]
    assert _hosts(gateway) == ["primary.test", "backup.test"]


def test_a_messages_stream_that_breaks_ends_with_an_error_event():
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _DELTA
            raise httpx.ReadError("connection reset")

    gateway = Gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Broken()))

    response = gateway.call("POST", MESSAGES, headers=AUTH, json={**_HELLO, "stream": True})

    last = _events(response)[-1]
    assert (last["type"], last["error"]["type"]) == ("error", "api_error")
    assert gateway.only_record().error_code == "upstream_stream_error"


def test_the_openai_endpoints_accept_the_key_in_x_api_key_too():
    gateway = Gateway(_completion)

    assert gateway.call("GET", "/v1/models", headers={"x-api-key": "caller-key"}).status_code == 200


def test_a_key_holder_can_ask_what_the_key_has_used_and_may_still_use():
    gateway = Gateway(_completion)
    gateway.store.used_tokens = 250
    gateway.store.used_cost = 1_250_000_000
    gateway.store.caller = dataclasses.replace(gateway.store.caller, limits=Limits(rpm=60, tpm=100000), quotas=(Quota(600, "5h"), Quota(1000, "day"), Quota(5_000_000_000, "day", USD)))

    answer = gateway.call("GET", "/v1/usage", headers=AUTH)
    with_api_key = gateway.call("GET", "/v1/usage", headers={"x-api-key": "caller-key", "anthropic-version": "2023-06-01"})
    refused = gateway.call("GET", "/v1/usage")

    usage = answer.json()
    assert answer.status_code == 200 and with_api_key.json() == usage
    assert (usage["object"], usage["key"], usage["limits"]) == ("usage", {"name": "eval-runner"}, {"rpm": 60, "tpm": 100000, "max_parallel": None})
    tomorrow = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    # No call has opened the five-hour window: nothing of it is used and it has no end yet.
    assert usage["quotas"] == [
        {"window": "5h", "unit": "tokens", "limit": 600, "used": 0, "remaining": 600, "resets_at": None},
        {"window": "day", "unit": "tokens", "limit": 1000, "used": 250, "remaining": 750, "resets_at": tomorrow.strftime("%Y-%m-%dT%H:%M:%SZ")},
        # A budget is told in dollars.
        {"window": "day", "unit": "usd", "limit": 5.0, "used": 1.25, "remaining": 3.75, "resets_at": tomorrow.strftime("%Y-%m-%dT%H:%M:%SZ")},
    ]
    assert usage["today"] == usage["month"] == {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_read_input_tokens": 0, "total_tokens": 250, "cost": 0.0}
    assert (refused.status_code, _error_code(refused)) == (401, "invalid_api_key")
    # Asking is not a call: nothing is sent upstream and nothing is logged.
    assert gateway.upstream_requests == [] and gateway.store.records == []


def test_a_monthly_quota_starts_over_on_the_first_and_an_overdrawn_one_has_nothing_left():
    gateway = Gateway(_completion)
    gateway.store.used_tokens = 1500
    gateway.store.caller = dataclasses.replace(gateway.store.caller, quotas=(Quota(1000, "month"),))

    usage = gateway.call("GET", "/v1/usage", headers=AUTH).json()

    now = datetime.now(UTC)
    first_of_next = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=UTC)
    assert [(quota["remaining"], quota["resets_at"]) for quota in usage["quotas"]] == [(0, first_of_next.strftime("%Y-%m-%dT%H:%M:%SZ"))]
    assert usage["limits"] == {"rpm": None, "tpm": None, "max_parallel": None}


def test_a_key_without_a_quota_reports_none():
    usage = Gateway(_completion).call("GET", "/v1/usage", headers=AUTH).json()

    assert usage["quotas"] == [] and usage["today"]["requests"] == 0


# -- budgets ----------------------------------------------------------------------------------------------------------


def test_a_budget_is_spent_by_what_the_calls_cost_and_a_model_nobody_priced_does_not_count():
    gateway = Gateway(_completion, frozen=True)
    # Three prompt tokens at $0.001 and two completion tokens at $0.002: $0.007 a call.
    gateway.store.models["chat-default"] = dataclasses.replace(gateway.store.models["chat-default"], price=ModelPrice(base=Rates(input=Decimal("0.001"), output=Decimal("0.002"))))
    gateway.store.caller = dataclasses.replace(gateway.store.caller, quotas=(Quota(10_000_000, "day", USD),))

    unpriced = gateway.call("POST", "/v1/embeddings", headers=AUTH, json={"model": "embed-default", "input": "a"})
    first = gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY)
    # $0.007 of $0.01: still admitted; this call crosses the budget and completes.
    second = gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY)
    third = gateway.call("POST", CHAT, headers=AUTH, json=_CHAT_BODY)

    assert [answer.status_code for answer in (unpriced, first, second, third)] == [200, 200, 200, 429]
    error = third.json()["error"]
    assert (error["type"], error["code"], third.headers["x-should-retry"]) == ("usage_limit_reached", "insufficient_quota", "false")
    assert error["message"] == "This API key has used its quota of $0.01 for the current day. The quota starts over in 14 h, at 2026-11-16 00:00 UTC."
    assert [entry.cost for entry in gateway.store.records] == [None, Decimal("0.007"), Decimal("0.007"), None]


def test_codex_is_told_a_window_once_by_whichever_of_its_quotas_is_nearer_its_end():
    resets = datetime(2026, 11, 15, 15, 0, 5, tzinfo=UTC)
    week = datetime(2026, 11, 16, tzinfo=UTC)
    uses = [
        QuotaUse(Quota(1000, "5h"), 100, resets),
        QuotaUse(Quota(nano_usd(Decimal("2")) or 0, "5h", USD), nano_usd(Decimal("1.5")) or 0, resets),
        QuotaUse(Quota(1000, "week"), 300, week),
    ]

    headers = clients.usage_headers(clients.CODEX, uses)

    # The five-hour window stands at 75%: its budget, not its tokens (10%).
    assert (headers["x-codex-primary-used-percent"], headers["x-codex-primary-window-minutes"]) == ("75.0", "300")
    assert (headers["x-codex-secondary-used-percent"], headers["x-codex-secondary-window-minutes"]) == ("30.0", "10080")
    assert clients.usage_headers("Claude Code", uses) == {}


IMAGES_URL = "/v1/images/generations"
IMAGE_ID = "d" * 32
_IMAGE_USAGE = {
    "input_tokens": 12,
    "input_tokens_details": {"text_tokens": 12, "image_tokens": 0},
    "output_tokens": 272,
    "output_tokens_details": {"image_tokens": 272, "text_tokens": 0},
    "total_tokens": 284,
}
_IMAGE_ANSWER = {"created": 1, "data": [{"b64_json": "aGk="}], "size": "1024x1024", "quality": "low", "output_format": "png", "usage": _IMAGE_USAGE}
_IMAGE_PRICE = ModelPrice(base=Rates(input=Decimal("0.000005"), input_image=Decimal("0.000008"), output_image=Decimal("0.00003")))


def _image_gateway(handler, **settings) -> Gateway:
    """A gateway whose key may also call one image model of an OpenAI-protocol service."""
    gateway = Gateway(handler, **settings)
    gateway.store.models["image-default"] = ResolvedModel(
        IMAGE_ID, "image-default", "image_generation", UpstreamTarget(IMAGE_ID, "OpenAI", "gpt-image-upstream", "http://upstream.test/v1", "upstream-key"), price=_IMAGE_PRICE
    )
    gateway.store.caller = dataclasses.replace(gateway.store.caller, allowed_model_ids=gateway.store.caller.allowed_model_ids | {IMAGE_ID})
    return gateway


def test_image_generation_is_relayed_as_it_is_and_logged_with_what_the_images_cost():
    gateway = _image_gateway(lambda request: httpx.Response(200, json=_IMAGE_ANSWER))
    asked = {"model": "image-default", "prompt": "a red square", "size": "1024x1024", "quality": "low", "moderation": "low", "user": "u-1"}

    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json=asked)

    assert response.status_code == 200
    # The answer is the service's own, image included; nothing of it is kept here.
    assert response.json() == _IMAGE_ANSWER
    sent = gateway.upstream_requests[-1]
    assert str(sent.url) == "http://upstream.test/v1/images/generations"
    assert sent.headers["authorization"] == "Bearer upstream-key"
    # Only the model name is the gateway's to change: every other parameter is the service's to read.
    assert gateway.upstream_json() == {**asked, "model": "gpt-image-upstream"}
    record = gateway.only_record()
    assert (record.endpoint, record.model, record.upstream_model_name, record.status_code, record.end_user) == ("images.generations", "image-default", "gpt-image-upstream", 200, "u-1")
    assert (record.usage.prompt_tokens, record.usage.completion_tokens, record.usage.total_tokens, record.usage.source) == (12, 272, 284, "reported")
    assert record.usage.details["generated_images"] == 1
    assert (record.usage.details["size"], record.usage.details["quality"]) == ("1024x1024", "low")
    # The image tokens at the image rate, not at the text rate the entry lacks for output.
    assert record.cost == 12 * Decimal("0.000005") + 272 * Decimal("0.00003")


def test_streamed_image_is_passed_on_as_it_comes_and_its_usage_is_logged():
    partial = b'event: image_generation.partial_image\ndata: {"type":"image_generation.partial_image","partial_image_index":0,"b64_json":"QUFB"}\n\n'
    completed = (
        b'event: image_generation.completed\ndata: {"type":"image_generation.completed","b64_json":"'
        + b"A" * (2 << 20)
        + b'","size":"1024x1024","quality":"low","usage":'
        + json.dumps(_IMAGE_USAGE).encode()
        + b"}\n\n"
    )
    body = partial + completed
    gateway = _image_gateway(lambda request: httpx.Response(200, headers=_SSE, stream=Chunks([body[index : index + 65536] for index in range(0, len(body), 65536)])))

    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json={"model": "image-default", "prompt": "a red square", "stream": True, "partial_images": 1})

    assert response.status_code == 200
    assert response.content == body
    # An image request has no ``stream_options``: its usage comes with the finished image.
    assert "stream_options" not in gateway.upstream_json()
    record = gateway.only_record()
    assert (record.stream, record.status_code, record.error_type) == (True, 200, None)
    assert (record.usage.total_tokens, record.usage.output_image_tokens, record.usage.details["generated_images"]) == (284, 272, 1)
    assert record.cost == 12 * Decimal("0.000005") + 272 * Decimal("0.00003")


def test_a_model_is_called_only_on_the_endpoint_of_its_kind():
    gateway = _image_gateway(lambda request: httpx.Response(200, json=_IMAGE_ANSWER))

    wrong_way = gateway.call("POST", IMAGES_URL, headers=AUTH, json={"model": "chat-default", "prompt": "a red square"})
    other_way = gateway.call("POST", CHAT, headers=AUTH, json={"model": "image-default", "messages": [{"role": "user", "content": "hi"}]})

    assert (wrong_way.status_code, _error_code(wrong_way)) == (400, "model_endpoint_mismatch")
    assert (other_way.status_code, _error_code(other_way)) == (400, "model_endpoint_mismatch")
    assert gateway.upstream_requests == []


def test_refused_image_request_is_the_services_verdict_and_costs_nothing():
    refusal = {"error": {"message": "Your request was rejected by the safety system.", "type": "image_generation_user_error", "code": "moderation_blocked"}}
    gateway = _image_gateway(lambda request: httpx.Response(400, json=refusal))

    response = gateway.call("POST", IMAGES_URL, headers=AUTH, json={"model": "image-default", "prompt": "refused"})

    assert (response.status_code, response.json()) == (400, refusal)
    record = gateway.only_record()
    assert (record.status_code, record.error_type, record.error_code, record.cost) == (400, "upstream_rejected", "moderation_blocked", None)


def test_models_endpoint_says_which_models_make_images():
    gateway = _image_gateway(_completion)
    # LiteLLM lists the image models as reading images. That is about the images they edit, which is said by
    # where the gateway carries images to them (see the image edit tests), not by the mark of a chat model.
    gateway.store.vision = {"image-default"}

    listed = {model["id"]: model["architecture"] for model in gateway.call("GET", "/v1/models", headers=AUTH).json()["data"]}

    assert listed["image-default"] == {"modality": "text->image", "input_modalities": ["text"], "output_modalities": ["image"]}
