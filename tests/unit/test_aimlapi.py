"""AIMLAPI declarations, endpoint mapping, and bounded inventory requests."""

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from api.db.model_contract import DiscoveryInput
from api.db.services.model_provider_service import catalog, discover_models
from common import settings
from common.app_config import get_factory_llm_infos
from core.llm import ChatModel, CvModel, EmbeddingModel, ModelMeta, aimlapi_endpoint, model_meta

PROVIDER = "aimlapi.com"


def test_aimlapi_preset_drivers_and_tokens_match_native(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    entries = catalog(PROVIDER)
    native = json.loads((Path(__file__).resolve().parents[2] / "configs/models/aimlapi.json").read_text())
    assert native["name"] == PROVIDER and len(entries) == len(native["models"]) == 9
    assert len({model.model_name for model in entries}) == 9
    assert sum("image2text" in model.model_types for model in entries) == 2
    assert sum(model.is_tools for model in entries) == 7
    for model, item in zip(entries, sorted(native["models"], key=lambda item: item["name"]), strict=True):
        assert model.model_name == item["name"] and model.max_tokens == item["max_tokens"]
        assert model.model_types == ["image2text" if value == "vision" else value for value in item["model_types"]]
        assert model.is_tools == item["tools"]["support"] == ("chat" in model.model_types)
    for registry in (ChatModel, CvModel, EmbeddingModel, ModelMeta):
        assert PROVIDER in registry
    monkeypatch.delenv("AIMLAPI_API_URL", raising=False)
    assert aimlapi_endpoint(None) == native["url"]["default"] == "https://api.aimlapi.com/v1"
    monkeypatch.setenv("AIMLAPI_API_URL", "https://configured.invalid/v1")
    assert aimlapi_endpoint(None) == "https://configured.invalid/v1"
    assert aimlapi_endpoint("https://explicit.invalid/v1") == "https://explicit.invalid/v1"


@pytest.mark.parametrize("bare", [True, False])
async def test_aimlapi_inventory_merges_endpoint_families_before_paging(monkeypatch: pytest.MonkeyPatch, bare: bool) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    name = "openai/gpt-4o"
    rows = [
        {"id": name, "type": "openai/chat-completions", "info": {"contextLength": 128000}},
        {"id": name, "type": "openai/responses/submit"},
        {"id": name, "type": "anthropic/messages"},
        {"id": name, "type": "openai/embeddings"},
        {"id": "audio", "type": "internal/text-to-speech"},
        {"id": "audio", "type": "internal/speech-to-text/submit"},
        {"id": "other", "type": "unknown"},
        {"id": "any/pixtral", "type": "anthropic/messages"},
        *({"id": f"model-{i}", "type": "openai/embeddings"} for i in range(123)),
    ]
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((str(request.url), request.headers.get("Authorization") == "Bearer synthetic"))
        return httpx.Response(200, json=rows if bare else {"data": rows, "total": len(rows)})

    monkeypatch.setattr(model_meta.AIMLAPI, "_client", lambda self: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    merged = await discover_models(PROVIDER, DiscoveryInput(api_key="synthetic", base_url="https://server.invalid/proxy/v1/"))
    assert requests == [("https://server.invalid/proxy/v1/models", True)]
    by_id = {entry.model_name: entry for entry in merged}
    assert len(by_id) == len(merged) == 133 and "audio" not in by_id and "other" not in by_id
    assert by_id[name].model_types == ["chat", "image2text", "embedding"]
    assert by_id[name].is_tools and by_id[name].max_tokens == 128000 and by_id[name].source == "remote"
    assert by_id["any/pixtral"].model_types == ["chat", "image2text"] and by_id["any/pixtral"].max_tokens == 8192
    assert by_id["model-122"].model_types == ["embedding"] and not by_id["model-122"].is_tools


@pytest.mark.parametrize("payload", [{"data": [], "has_more": True}, {"data": [], "total": 1}, {"error": "private data"}, None, {"data": [{"id": "bad@name", "type": "openai/embeddings"}]}])
async def test_aimlapi_inventory_rejects_partial_or_unsafe_rows(monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(model_meta.AIMLAPI, "_client", lambda self: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    with pytest.raises(model_meta.DiscoveryError) as exc:
        await model_meta.AIMLAPI("synthetic", "https://server.invalid").get_model_list()
    assert not any(value in str(exc.value) for value in ("private data", "synthetic", "server.invalid", "bad@name"))


async def test_aimlapi_discovery_cancellation_closes_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stop(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    client = httpx.AsyncClient(transport=httpx.MockTransport(stop))
    monkeypatch.setattr(model_meta.AIMLAPI, "_client", lambda self: client)
    with pytest.raises(asyncio.CancelledError):
        await model_meta.AIMLAPI("synthetic", "https://server.invalid").get_model_list()
    assert client.is_closed


@pytest.mark.parametrize(
    "base,trusted",
    [
        ("https://api.aimlapi.com/v1", True),
        ("http://127.0.0.1:8000/team/v1/", True),
        ("http://127.0.0.1:8000/other/v1", False),
        ("http://127.0.0.1:8001/team/v1", False),
        ("https://api.aimlapi.com.invalid/v1", False),
    ],
)
async def test_aimlapi_sdk_scope_includes_prefix_and_blocks_redirects(monkeypatch: pytest.MonkeyPatch, base: str, trusted: bool) -> None:
    monkeypatch.setenv("AIMLAPI_SOURCE", "agent/scope")
    monkeypatch.setenv("AIMLAPI_PARTNER_ID", "operator")
    monkeypatch.setenv("AIMLAPI_API_URL", "http://127.0.0.1:8000/team/v1")

    def check(client: Any) -> None:
        headers = client.default_headers
        assert headers.get("X-AIMLAPI-Source") == ("agent/scope" if trusted else "agent/multirag")
        assert headers.get("X-AIMLAPI-Partner-ID") == ("operator" if trusted else None)
        assert not client._client.follow_redirects
        assert str(client.base_url) == base.rstrip("/") + "/"

    for registry in (ChatModel, CvModel, EmbeddingModel):
        model = registry[PROVIDER]("fixture", "test-model", base_url=base)
        try:
            check(model.client)
            if registry is not EmbeddingModel:
                check(model.async_client)
        finally:
            model.client.close()
            if registry is not EmbeddingModel:
                await model.async_client.close()


def test_aimlapi_attribution_defaults_do_not_require_a_partner(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.aimlapi_utils import model_headers

    monkeypatch.delenv("AIMLAPI_PARTNER_ID", raising=False)
    monkeypatch.setenv("AIMLAPI_SOURCE", "  ")
    assert model_headers("https://api.aimlapi.com") == {"X-AIMLAPI-Source": "agent/multirag"}
    monkeypatch.setenv("AIMLAPI_SOURCE", "invalid\r\nsource")
    with pytest.raises(ValueError, match="Invalid AIMLAPI attribution"):
        model_headers("https://api.aimlapi.com/v1")
