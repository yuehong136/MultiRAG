"""Validate the single deployed TGI or TEI model against the registered adapter."""

import asyncio
from typing import Any

import httpx
import pytest

from core.llm import ModelMeta
from core.llm.model_meta import Base, DiscoveryError


@pytest.mark.parametrize(
    ("kind", "limits", "capability", "tokens"),
    [
        ({"embedding": {"pooling": "cls"}}, {"max_input_length": 512, "max_total_tokens": 1024}, "embedding", 512),
        ({"rerank": {}}, {"max_total_tokens": 1024}, "rerank", 1024),
        ({"reranker": {}}, {"max_input_length": 0, "max_total_tokens": 2048}, "rerank", 2048),
        ("text-embedding", {}, "embedding", 8192),
        ("text-generation", {"max_input_length": None}, "chat", 8192),
        ("text2text-generation", {"max_input_length": 32768}, "chat", 32768),
    ],
)
async def test_info_for_each_inference_instance(monkeypatch: pytest.MonkeyPatch, kind: Any, limits: dict[str, Any], capability: str, tokens: int) -> None:
    calls = []

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/inference/info"
        assert request.headers.get("Authorization") == ("Bearer local" if request.url.host == "one.example" else None)
        calls.append(request.url.host)
        return httpx.Response(200, json={"model_id": "org/" + request.url.host, "model_type": kind, **limits})

    monkeypatch.setattr(Base, "_client", lambda self: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    rows = await asyncio.gather(*(ModelMeta["HuggingFace"](key, "https://" + host + "/inference/").get_model_list() for host, key in (("one.example", "local"), ("two.example", ""))))
    assert sorted(calls) == ["one.example", "two.example"]
    for (row,), host in zip(rows, ("one.example", "two.example"), strict=True):
        assert row.name == "org/" + host and row.max_tokens == tokens and row.model_types == [capability] and not row.features


@pytest.mark.parametrize(
    "data",
    [
        {},
        [],
        {"model_id": "", "model_type": "text-generation"},
        {"model_id": "a", "model_type": []},
        {"model_id": "a", "model_type": {"unknown": {}}},
        {"model_id": "a", "model_type": "text-generation", "max_input_length": -1},
        {"model_id": "a", "model_type": "text-generation", "max_total_tokens": False},
    ],
)
async def test_invalid_inference_info_rejected(monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    monkeypatch.setattr(Base, "_client", lambda self: httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=data))))
    with pytest.raises(DiscoveryError):
        await ModelMeta["HuggingFace"]("", "https://model.example").get_model_list()


async def test_inference_info_sanitizes_transport_and_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    async def reply(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/redirect/info":
            return httpx.Response(307, headers={"Location": "https://redirect.example"}, text="secret-token")
        if request.url.path == "/timeout/info":
            raise httpx.ReadTimeout("secret-token", request=request)
        raise asyncio.CancelledError

    monkeypatch.setattr(Base, "_client", lambda self: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    for action in ("redirect", "timeout"):
        with pytest.raises(DiscoveryError) as caught:
            await ModelMeta["HuggingFace"]("secret-token", "https://model.example/" + action).get_model_list()
        assert "secret-token" not in str(caught.value)
    with pytest.raises(asyncio.CancelledError):
        await ModelMeta["HuggingFace"]("secret-token", "https://model.example/cancel").get_model_list()
    for base in ("", "http://untrusted.example", "https://name@host", "https://host/api?token=secret"):
        with pytest.raises(ValueError):
            await ModelMeta["HuggingFace"]("secret-token", base).get_model_list()
    assert calls == ["/redirect/info", "/timeout/info", "/cancel/info"]


@pytest.mark.parametrize("base,send", [("https://private.example/service", True), ("http://192.0.2.1", False), ("http://private.example", False), ("http://127.0.0.1:19001", True)])
def test_existing_plain_http_inference_never_gets_credentials(base: str, send: bool) -> None:
    from core.llm.model_meta import huggingface_inference_headers

    headers = huggingface_inference_headers("service-key", base)
    assert headers.get("Authorization") == ("Bearer service-key" if send else None)
    assert "Authorization" not in huggingface_inference_headers("x", base)


@pytest.mark.parametrize(("status", "suffix"), [(503, " (HTTP 503)"), (302, " (HTTP 302)"), ("503 private", ""), (None, ""), (200.0, ""), (True, ""), (600, ""), (0, "")])
def test_tei_rerank_discloses_only_valid_response_status(monkeypatch: pytest.MonkeyPatch, status: object, suffix: str) -> None:
    from common import model_http
    from core.llm import RerankModel

    closed = []

    class Response:
        status_code = status
        text = "private service-key"
        reason = "upstream secret"

        def json(self) -> None:
            pytest.fail("An unsuccessful HTTP response must not be parsed")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(model_http, "post", lambda *args, **kwargs: Response())
    with pytest.raises(ValueError) as error:
        RerankModel["HuggingFace"]("service-key", base_url="https://private.example/v1").similarity("query", ["doc"])
    assert str(error.value) == "HuggingFace rerank request failed" + suffix
    assert closed == [True]
