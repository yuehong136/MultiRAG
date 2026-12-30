"""The refreshed Qwen presets must remain usable through both catalog views."""

import pytest

from api.db.services.model_provider_service import catalog, supported_capabilities
from common import settings
from common.app_config import get_factory_llm_infos


def test_qwen_catalog_keeps_private_entries_and_multiple_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    models = {item.model_name: item for item in catalog("Tongyi-Qianwen")}
    assert len(models) == 116
    vl = models["qwen3-vl-plus"]
    assert vl.model_types == ["image2text", "chat"]
    assert vl.max_tokens == 256000 and vl.is_tools
    assert "qwen-tts-flash" not in models
    assert models["qwen3-tts-flash"].model_types == ["tts"]
    for name in ("qwen-asr-flash", "fun-asr", "fun-asr-flash-2026-06-15"):
        assert models[name].model_types == ["speech2text"]
    assert models["qwen3.5-omni-plus"].model_types == ["chat", "speech2text", "image2text"]
    assert models["qwen-vl-ocr"].model_types == ["ocr", "image2text"]
    assert models["qwen3-tts-instruct-flash"].model_types == ["tts"]
    assert models["qwen3-asr-flash-realtime"].model_types == ["speech2text"]
    assert models["qwen3.6-plus"].is_tools and models["qwen3.6-plus"].max_tokens == 1000000
    assert models["wan2.7-image-pro"].model_types == ["image_generation"]
    assert models["qwen-flash"].max_tokens == 1048576
    assert not models.keys() & {
        "qwq-32b",
        "qwen3-1.7b",
        "qwq-plus-latest",
        "qwen-turbo-2025-04-28",
        "qwen3-4b",
        "qwen3-0.6b",
        "qwen-turbo-latest",
        "qianwen-deepresearch-30b-a3b-131k",
        "Moonshot-Kimi-K2-Instruct",
    }
    assert {"ocr", "image2text", "embedding", "rerank", "speech2text", "chat", "tts"} <= supported_capabilities("Tongyi-Qianwen")
