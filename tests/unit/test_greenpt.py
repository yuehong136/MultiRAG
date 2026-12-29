"""GreenPT registry, endpoint normalization, strict discovery and recordings."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import requests

from api.db.model_contract import DiscoveryInput
from api.db.services.model_provider_service import catalog, discover_models
from common import model_http, settings
from common.app_config import get_factory_llm_infos
from core.llm import ChatModel, EmbeddingModel, ModelMeta, RerankModel, Seq2txtModel, greenpt_endpoint, model_meta

PROVIDER = "GreenPT"


def test_catalog_and_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    native = json.loads((Path(__file__).resolve().parents[2] / "configs/models/greenpt.json").read_text())
    registry = catalog(PROVIDER)
    assert greenpt_endpoint(None) == native["url"]["default"] + "/v1" == "https://api.greenpt.ai/v1"
    assert len(registry) == len(native["models"]) == 6
    for entry, model in zip(registry, sorted(native["models"], key=lambda x: x["name"]), strict=True):
        assert entry.model_name == model["name"] and entry.max_tokens == model["max_tokens"]
        assert entry.is_tools == model.get("tools", {}).get("support", False)
        assert entry.model_types == ["speech2text" if x == "asr" else x for x in model["model_types"]]
    assert all(PROVIDER in table for table in [ModelMeta, ChatModel, EmbeddingModel, RerankModel, Seq2txtModel])
    for url in [None, "https://api.greenpt.ai/", "https://api.greenpt.ai/v1/", "https://api.greenpt.ai/v1/rerank"]:
        assert RerankModel[PROVIDER]("key", base_url=url).base_url == "https://api.greenpt.ai/v1/rerank"


async def test_discovery_filters_unsupported_modalities(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    requests_seen = []
    payload: dict[str, Any] = {
        "data": [{"id": name} for name in ("green-embedding", "green-rerank", "green-s", "green-s-pro", "qwen3-embedding-8b", "glm-5.2", "kimi-k2.7-code", "alias", "tts", "vision-chat", "ocr-1")]
    }

    def handle(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, str(request.url), request.headers.get("Authorization") == "Bearer key"))
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(model_meta.GreenPT, "_client", lambda self: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    data = await discover_models(PROVIDER, DiscoveryInput(api_key="key", base_url="https://test.invalid/proxy/v1/"))
    assert requests_seen == [("GET", "https://test.invalid/proxy/v1/models", True)]
    models = {item.model_name: item for item in data}
    assert len(models) == 9 and all(row.source == "remote" for row in models.values())
    assert models["green-s"].model_types == models["green-s-pro"].model_types == ["speech2text"]
    assert models["green-rerank"].model_types == ["rerank"] and models["qwen3-embedding-8b"].model_types == ["embedding"]
    assert models["green-embedding"].max_tokens == models["qwen3-embedding-8b"].max_tokens == 32768
    assert models["glm-5.2"].is_tools and models["glm-5.2"].max_tokens == 1000000
    assert not models["alias"].is_tools and models["vision-chat"].model_types == ["chat"]
    for malformed in ({"data": [{"id": ""}]}, {"data": [{"id": "x"}, {"id": "x"}]}, {"data": [], "has_more": True}, {"data": [{"id": "a@t"}]}, {"error": "secret"}):
        payload = malformed
        with pytest.raises(ValueError) as error:
            await ModelMeta[PROVIDER]("key").get_model_list()
        assert "secret" not in str(error.value)
    before = len(requests_seen)
    for key, base in [("", "https://api.greenpt.ai/v1"), ("fixture", "http://example.invalid"), ("fixture", "https://user:wrong@example.invalid/")]:
        with pytest.raises(ValueError):
            await ModelMeta[PROVIDER](key, base).get_model_list()
    assert len(requests_seen) == before


def test_greenpt_audio_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    audio = tmp_path / "fixture-private.wav"
    audio.write_bytes(b"sample")
    payload: Any = {"results": {"channels": [{"alternatives": [{"transcript": " only spoken text "}]}]}}
    requests_seen = []
    status = 200

    def respond(url: str, **options: Any) -> requests.Response:
        assert url == "https://example.invalid/gateway/v1/listen"
        assert options["headers"] == {"Authorization": "Token private", "Content-Type": "audio/wav"}
        assert options["data"].read() == b"sample" and options["timeout"] > 0 and not options["allow_redirects"]
        requests_seen.append(options["params"])
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode()
        response._content_consumed = True
        return response

    monkeypatch.setattr(model_http, "post", respond)
    adapter = Seq2txtModel[PROVIDER]("private", "green-s", base_url="https://example.invalid/gateway")
    text, tokens = adapter.transcription(audio, language="en", punctuate=True)
    assert requests_seen == [{"model": "green-s", "language": "en", "punctuate": "true"}] and text == "only spoken text" and tokens > 0
    for option in ({"language": "en\nother"}, {"url": "other"}, {"model": "other"}, {"callback": "not allowed"}, {"punctuate": "true"}):
        with pytest.raises(ValueError):
            adapter.transcription(audio, **option)
    assert len(requests_seen) == 1
    for payload in (
        [],
        {},
        {"results": []},
        {"results": {"channels": "bad"}},
        {"results": {"channels": []}},
        {"results": {"channels": [{"alternatives": [{"transcript": 123}]}]}},
        {"results": {"channels": [{"alternatives": [{"transcript": " "}]}]}},
    ):
        with pytest.raises(ValueError, match="Invalid GreenPT"):
            adapter.transcription(audio)
    for status in (302, 401, 500):
        with pytest.raises(ValueError, match="request failed"):
            adapter.transcription(audio)
    assert "private" not in caplog.text and text not in caplog.text
