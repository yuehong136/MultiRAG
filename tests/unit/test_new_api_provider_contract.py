"""Do not silently fall back to another provider, gateway path or model type."""

import json

import pytest

from api.db.model_contract import ConnectionCandidate
from api.db.provider_catalog import provider_transport
from api.db.services.model_provider_service import candidate_models, supported_capabilities
from common import settings
from common.app_config import get_factory_llm_infos
from core.llm import ChatModel, CvModel, EmbeddingModel, ModelMeta, RerankModel, Seq2txtModel, TTSModel
from core.llm.new_api import CAPABILITIES, connection, wire_name


def test_new_api_provider_capabilities_and_url_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    assert supported_capabilities("New API") == CAPABILITIES
    for registry in (ChatModel, CvModel, EmbeddingModel, RerankModel, Seq2txtModel, TTSModel, ModelMeta):
        assert "New API" in registry
    envelope = json.dumps({"api_key": "credential", "is_tools": False})
    assert provider_transport("New API", envelope, "https://gateway.invalid/proxy/", "") == ("credential", "https://gateway.invalid/proxy/v1", "")
    assert wire_name("org/model___New API") == "org/model"
    for url in ("https://gateway.invalid/proxy/v1", "https://gateway.invalid/proxy/v1/rerank/"):
        reranker = RerankModel["New API"](envelope, "org/rerank___New API", url)
        assert reranker.base_url == "https://gateway.invalid/proxy/v1/rerank"
        assert reranker.headers["Authorization"] == "Bearer credential"
    for kind in ("image_generation", "ocr", "video_generation"):
        candidate = ConnectionCandidate.model_validate({"api_key": "test", "base_url": "https://gateway.invalid", "custom_models": [{"model_name": "name", "model_types": [kind], "max_tokens": 8192}]})
        with pytest.raises(ValueError):
            candidate_models("New API", candidate)


@pytest.mark.parametrize(
    "base", ["", "https://127.0.0.1:bad", "https://private@host.invalid", "http://gateway.invalid", "https://host.invalid/a/../b", "https://host.invalid/a?key=private", "https://169.254.169.254"]
)
def test_new_api_invalid_base_never_reaches_sdk(base: str) -> None:
    with pytest.raises(ValueError) as error:
        connection("private", base)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("key", ["", '{"api_key":"value","unknown":1}', "  ", '{"api_key":null}', "bad\nkey"])
def test_new_api_rejects_unusable_credentials(key: str) -> None:
    with pytest.raises(ValueError):
        connection(key, "https://gateway.invalid/v1")
