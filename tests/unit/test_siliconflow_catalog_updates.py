"""The two catalogs preserve provider limits and Kimi policy behavior."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db

ROOT = Path(__file__).resolve().parents[2]
NAMES = ["Pro/deepseek-ai/DeepSeek-V4-Pro", "Pro/deepseek-ai/DeepSeek-V4-Flash", "Pro/moonshotai/Kimi-K2.6", "Pro/zai-org/GLM-5.1"]


def test_four_models_have_exact_identifiers_contexts_and_capabilities() -> None:
    native = json.loads((ROOT / "configs/models/siliconflow.json").read_text())
    python = json.loads((ROOT / "configs/llm_factories.json").read_text())
    factory = next(item for item in python["factory_llm_infos"] if item["name"] == "SILICONFLOW")
    for index, name in enumerate(NAMES):
        native_models = [model for model in native["models"] if model["name"] == name]
        python_models = [model for model in factory["llm"] if model["llm_name"] == name]
        assert len(native_models) == len(python_models) == 1
        assert native_models[0]["max_tokens"] == [1048576, 1048576, 262144, 200000][index]
        assert python_models[0]["max_tokens"] == [1048576, 1048576, 262144, 200000][index]
        assert native_models[0]["max_completion_tokens"] == python_models[0]["max_completion_tokens"] == [393216, 393216, 65536, 128000][index]
        assert native_models[0]["model_types"] == (["chat", "vision"] if index == 2 else ["chat"])
        assert python_models[0]["mdl_type"] == (["image2text", "chat"] if index == 2 else "chat")
        assert python_models[0]["is_tools"] is True
        assert ("IMAGE2TEXT" in python_models[0]["tags"]) is (index == 2)


@pytest.mark.parametrize("discovery", [False, True])
def test_public_catalog_exposes_pro_models_with_exact_capabilities(client: TestClient, discovery: bool, async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(async_db, "scalar", AsyncMock(return_value=None))
    client.app.dependency_overrides[get_async_db] = lambda: async_db
    path = "/api/v1/providers/SILICONFLOW/models"
    response = client.post(f"{path}/discovery", json={}) if discovery else client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 0
    embedding = [model for model in payload["data"]["items"] if model["model_name"] == "BAAI/bge-m3"]
    assert len(embedding) == 1
    assert embedding[0]["model_types"] == ["embedding"]
    window = "max_tokens" if discovery else "context_length"
    assert embedding[0][window] == 8192
    assert "max_output" not in embedding[0]
    qwen = [model for model in payload["data"]["items"] if model["model_name"].casefold() == "qwen/qwen3.5-4b"]
    assert len(qwen) == 1 and qwen[0]["model_name"] == "Qwen/Qwen3.5-4B"
    assert qwen[0]["model_types"] == ["image2text", "chat"] and qwen[0]["is_tools"] is True
    assert qwen[0][window] == 262144 and qwen[0]["max_output"] == 32768
    if not discovery:
        assert all(not {"max_tokens", "max_completion_tokens", "content_length"}.intersection(row) for row in payload["data"]["items"])
    for index, name in enumerate(NAMES):
        models = [model for model in payload["data"]["items"] if model["model_name"] == name]
        assert len(models) == 1
        assert models[0]["max_output"] == [393216, 393216, 65536, 128000][index]
        assert models[0][window] == [1048576, 1048576, 262144, 200000][index]
        assert models[0]["model_types"] == (["image2text", "chat"] if index == 2 else ["chat"])
        assert models[0]["is_tools"] is True
        if discovery:
            assert models[0]["source"] == "static"
            assert models[0]["features"] == ["is_tools"]
    if discovery:
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("reasoning,temperature", [(False, 0.6), (True, 1.0)])
def test_kimi_k26_matches_family_generation_policy(reasoning: bool, temperature: float) -> None:
    from core.llm import SupportedLiteLLMProvider
    from core.llm.chat import _apply_model_family_policies

    config, _ = _apply_model_family_policies(
        "Pro/moonshotai/Kimi-K2.6", gen_conf={"reasoning": reasoning, "temperature": 0.2}, request_kwargs={}, backend="litellm", provider=SupportedLiteLLMProvider.SILICONFLOW
    )
    assert config["temperature"] == temperature and config["top_p"] == 0.95
    assert config["thinking"] == {"type": "enabled" if reasoning else "disabled"}
