"""Check endpoint policy at the actual HTTP and SDK boundaries."""

from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

import httpx
import httpx2
import pytest
import requests

from common import model_http
from core.llm import ChatModel, EmbeddingModel, ModelMeta
from tests.support.model_http import admit_model


@pytest.mark.parametrize("url", ["https://localhost", "http://127.0.0.1:8000", "http://[::1]:1234", "https://198.18.0.23"])
def test_hosted_and_self_hosted_services_use_separate_rules(url: str) -> None:
    assert model_http._destination(url, True) is None
    with pytest.raises(ValueError, match="not permitted"):
        model_http._destination(url, False)


@pytest.mark.parametrize("url", ["", "ftp://model", "http:///chat", "https://service:99999", "https://user@service", "http://service#part"])
def test_malformed_service_is_rejected_before_lookup(url: str) -> None:
    for allow_private in (True, False):
        with pytest.raises(ValueError, match="not permitted"):
            model_http._destination(url, allow_private)


def test_driver_policy_does_not_follow_compatible_wire_format() -> None:
    for provider in ("VLLM", "Builtin", "LocalAI", "FunASR", "GPUStack", "New API", "ModelScope", "Ollama", "LM-Studio", "Xinference"):
        assert model_http.local_driver(provider)
    for provider in ("OpenAI", "DeepSeek", "OpenAI-API-Compatible", "Azure-OpenAI", "unregistered"):
        assert not model_http.local_driver(provider)
    assert model_http.local_driver("HuggingFace", "https://service/root")
    assert not model_http.local_driver("HuggingFace", "https://service/root/v1")
    assert model_http.configured_endpoint("http://service/parse", " http://service/parse/ ")
    assert not model_http.configured_endpoint("http://service/parse/job", "http://service/parse")
    assert not model_http.configured_endpoint("", "")


@pytest.mark.parametrize("version", [1, 2])
async def test_sdk_pins_host_and_sni_for_both_client_versions(monkeypatch: pytest.MonkeyPatch, version: int) -> None:
    wire: list[Any] = []
    urls: list[str] = []
    module: Any = httpx if version == 1 else httpx2

    def resolve(url: str) -> tuple[str, str]:
        urls.append(url)
        return "model.example", "8.8.8.8"

    def send(_transport: Any, request: Any) -> Any:
        # The transport iterates the stream even when .content is cached.
        assert b"".join(request.stream) == request.content
        wire.append(request)
        return module.Response(200, json={"ok": True})

    async def async_send(_transport: Any, request: Any) -> Any:
        assert b"".join([chunk async for chunk in request.stream]) == request.content
        wire.append(request)
        return module.Response(200, json={"ok": True})

    monkeypatch.setattr(model_http, "assert_url_is_safe", resolve)
    monkeypatch.setattr(module.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(module.AsyncHTTPTransport, "handle_async_request", async_send)
    endpoint = "https://model.example:9443/v1/chat?auth=private"
    sync = module.Client(transport=model_http.ModelTransport()) if version == 1 else model_http.sdk_client()
    async_client = module.AsyncClient(transport=model_http.AsyncModelTransport()) if version == 1 else model_http.async_sdk_client()
    with sync:
        assert str(sync.post(endpoint, json={"k": 1}).request.url) == endpoint
    async with async_client:
        assert str((await async_client.post(endpoint, json={"k": 1})).request.url) == endpoint
    assert urls == ["https://model.example:9443"] * 2
    for request in wire:
        assert request.url.host == "8.8.8.8"
        assert request.headers["host"] == "model.example:9443"
        assert request.extensions["sni_hostname"] == "model.example"
        assert request.url.query == b"auth=private" and request.content


def test_sync_model_session_closes_redirect_and_proxy_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    def send(_session: requests.Session, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        assert not _session.trust_env and not kwargs["allow_redirects"] and not kwargs["proxies"]
        sent.append(str(request.url))
        return requests.Response()

    monkeypatch.setattr(requests.Session, "send", send)
    with pytest.raises(ValueError, match="not permitted"):
        model_http.post("http://127.0.0.1:8000/chat", timeout=1)
    assert not sent
    model_http.post("http://127.0.0.1:8000/chat", allow_private=True, timeout=1)
    assert sent == ["http://127.0.0.1:8000/chat"]


@pytest.fixture
def model_service() -> Iterator[tuple[str, list[str]]]:
    calls: list[str] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def respond(self, body: bytes) -> None:
            calls.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self.respond(b'{"data":[{"id":"sample"}]}')

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.endswith("/echo"):
                self.respond(body)
            elif self.path.endswith("/audio/speech"):
                self.respond(b"sample audio")
            elif self.path.endswith("/embeddings"):
                self.respond(b'{"object":"list","data":[{"index":0,"embedding":[1.0,2.0],"object":"embedding"}],"usage":{"prompt_tokens":2,"total_tokens":2}}')
            else:
                self.respond(b'{"model":"sample","choices":[{"index":0,"message":{"role":"assistant","content":"ready"},"finish_reason":"stop"}],"usage":{"total_tokens":1}}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/root", calls
        finally:
            server.shutdown()
            worker.join(timeout=5)
    assert not worker.is_alive()


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_pinned_transport_sends_the_request_body(model_service: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch, version: int, asynchronous: bool) -> None:
    base, calls = model_service
    endpoint = base.replace("127.0.0.1", "model.example") + "/echo"
    payload = b'{"model":"sample","input":"hello"}'
    headers = {"Content-Length": str(len(payload))}

    def resolve(url: str) -> tuple[str, str]:
        assert url == endpoint.removesuffix("/root/echo")
        return "model.example", "127.0.0.1"

    async def chunks() -> AsyncIterator[bytes]:
        yield payload[:10]
        yield payload[10:]

    monkeypatch.setattr(model_http, "assert_url_is_safe", resolve)
    if asynchronous:
        async_client = httpx.AsyncClient(transport=model_http.AsyncModelTransport()) if version == 1 else model_http.async_sdk_client()
        async with async_client:
            response = await async_client.post(endpoint, content=chunks(), headers=headers)
    else:
        sync_client = httpx.Client(transport=model_http.ModelTransport()) if version == 1 else model_http.sdk_client()
        with sync_client:
            response = sync_client.post(endpoint, content=payload, headers=headers)
    assert response.content == payload
    assert str(response.request.url) == endpoint
    assert calls == ["/root/echo"]


async def test_registered_clients_distinguish_vllm_from_hosted_compatible(model_service: tuple[str, list[str]]) -> None:
    from core.llm.model_meta import DiscoveryError

    base, calls = model_service
    with pytest.raises(DiscoveryError):
        await ModelMeta["OpenAI-API-Compatible"]("fixture", base).get_model_list()
    assert not calls
    models = await ModelMeta["VLLM"]("fixture", base).get_model_list()
    assert [model.name for model in models] == ["sample"]
    history = [{"role": "user", "content": "status"}]
    for provider in ("VLLM", "OpenAI-API-Compatible"):
        model = ChatModel[provider]("fixture", "sample", base, max_retries=0)
        try:
            answer, _ = await model.async_chat("", history)
            assert answer == "ready" if provider == "VLLM" else "**ERROR**" in answer
        finally:
            await model.async_client.close()
            model.client.close()
    embed = EmbeddingModel["VLLM"]("fixture", "sample", base)
    try:
        vectors, used = embed.encode(["one"])
        assert vectors.tolist() == [[1.0, 2.0]] and used == 2
    finally:
        embed.client.close()
    assert calls == ["/root/v1/models", "/root/v1/chat/completions", "/root/v1/embeddings"]


def test_admitted_model_opens_one_exact_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        admit_model(patch.setattr, "http://127.0.0.1:23456/v1")
        assert model_http._destination("http://127.0.0.1:23456/v1/chat/completions", False) is None
        for url in ("http://127.0.0.1:23457/v1", "https://127.0.0.1:23456/v1", "http://localhost:23456/v1", "http://10.0.0.1:23456/v1", "http://user@127.0.0.1:23456/v1"):
            with pytest.raises(ValueError, match="not permitted"):
                model_http._destination(url, False)
    with pytest.raises(ValueError, match="not permitted"):
        model_http._destination("http://127.0.0.1:23456/v1", False)


@pytest.mark.parametrize("url", ["http://localhost:23456/v1", "http://10.0.0.1:23456/v1", "https://127.0.0.1:23456/v1", "http://127.0.0.1/v1", "http://user@127.0.0.1:23456/v1"])
def test_only_a_loopback_model_can_be_admitted(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    with pytest.raises(ValueError, match="exact loopback"):
        admit_model(monkeypatch.setattr, url)


def test_disposable_service_port_is_unavailable_to_owned_provider(owned_model_http: None) -> None:
    import errno

    from common.config_utils import CONFIGS

    address = (CONFIGS["postgresql"]["host"], int(CONFIGS["postgresql"]["port"]))
    with ThreadingHTTPServer(address, BaseHTTPRequestHandler, bind_and_activate=False) as server:
        with pytest.raises(OSError) as rejected:
            server.server_bind()
        assert rejected.value.errno == errno.EADDRINUSE


async def test_azure_chat_and_stepfun_speech_use_guarded_transports(owned_model_http: None, model_service: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER

    from core.llm import TTSModel

    base, calls = model_service
    checked: list[str] = []
    resolve = model_http._destination

    def capture(url: str, allow_private: bool) -> tuple[str, str] | None:
        assert not allow_private
        checked.append(url)
        return resolve(url, allow_private)

    monkeypatch.setattr(model_http, "_destination", capture)
    model = ChatModel["Azure-OpenAI"]('{"api_key":"fixture","api_version":"2024-02-01"}', "sample", base, provider="Azure-OpenAI", max_retries=0)
    GLOBAL_LOGGING_WORKER.start()
    try:
        answer, used = await model.async_chat("", [{"role": "user", "content": "status"}], {})
        assert answer == "ready" and used == 1
    finally:
        await GLOBAL_LOGGING_WORKER.stop()
        await GLOBAL_LOGGING_WORKER.clear_queue()
    speech = TTSModel["StepFun"]("fixture", "sample", base)
    audio, charges = list(speech.tts("hello"))
    assert audio == b"sample audio" and charges > 0
    assert calls == ["/root/openai/deployments/sample/chat/completions?api-version=2024-02-01", "/root/v1/audio/speech"]
    assert checked == [base.removesuffix("/root") + path for path in calls]
