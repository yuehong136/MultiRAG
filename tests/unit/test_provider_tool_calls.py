"""Tool declarations and regional API requests for the active chat adapters."""

import json
from pathlib import Path

import pytest

from api.db.provider_catalog import normalize_model_transport, provider_transport, provider_urls
from api.db.services.model_provider_service import public_catalog, static_discoveries, validate_key
from common import settings
from common.app_config import get_factory_llm_infos
from core.llm import ChatModel, CvModel


@pytest.mark.parametrize(("file", "provider", "count"), [("huaweicloud", "HuaweiCloud", 14), ("qiniu", "Qiniu", 45), ("jina", "Jina", 1), ("siliconflow", "SILICONFLOW", 7)])
def test_tool_presets_match_actual_capabilities(monkeypatch: pytest.MonkeyPatch, file: str, provider: str, count: int) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    native = json.loads((Path(__file__).resolve().parents[2] / "configs" / "models" / f"{file}.json").read_text())["models"]
    supported = {item["name"] for item in native if (item.get("tools") or {}).get("support") is True}
    assert len(supported) == count
    rows = public_catalog(provider)
    assert provider in ChatModel
    discovered = static_discoveries(provider, "")
    for name in supported:
        declarations = [row for row in rows if row.model_name == name]
        assert len(declarations) == 1 and declarations[0].is_tools
        assert "chat" in declarations[0].model_types
        if "image2text" in declarations[0].model_types:
            assert provider in CvModel
        assert discovered[name].is_tools and "is_tools" in discovered[name].features
    if provider != "SILICONFLOW":
        assert {row.model_name for row in rows if row.is_tools} == supported
    if provider == "Jina":
        assert {"rerank", "embedding", "chat"} == {cap for row in rows for cap in row.model_types}
    if provider == "HuaweiCloud":
        assert discovered["qwen2.5-vl-72b"].model_types == ["chat", "image2text"]
    with pytest.raises(ValueError):
        validate_key(provider, " ")


def test_huawei_regions_resolve_once_without_credential_or_endpoint_crossover() -> None:
    urls = provider_urls("HuaweiCloud")
    assert urls == {"cn-southwest-2": "https://api.modelarts-maas.com", "ap-southeast-1": "https://api-ap-southeast-1.modelarts-maas.com"}
    for region, value in urls.items():
        raw = {"llm_factory": "HuaweiCloud", "region": region, "api_key": "fixture"}
        config = normalize_model_transport(raw)
        assert config["api_base"] == value and "api_base" not in raw
        assert provider_transport("HuaweiCloud", "fixture", value, region) == ("fixture", value, region)
        assert provider_transport("HuaweiCloud", "fixture", "https://private.invalid/v2", region)[1] == "https://private.invalid/v2"
    with pytest.raises(ValueError, match="region"):
        provider_transport("HuaweiCloud", "fixture", urls["cn-southwest-2"], "ap-southeast-1")
    with pytest.raises(ValueError, match="region"):
        provider_transport("HuaweiCloud", "fixture", "", "not-a-region")
    assert provider_transport("HuaweiCloud", "fixture", "", "")[1] == urls["cn-southwest-2"]
    assert provider_transport("SILICONFLOW", "fixture", "", "intl")[1] == "https://api.siliconflow.com/v1"


@pytest.mark.parametrize(
    ("factory", "name", "mode", "effort", "expected"),
    [
        ("HuaweiCloud", "qwen3-32b", None, "", {}),
        ("HuaweiCloud", "qwen3-32b", "enabled", "", {"thinking": {"type": "enabled"}}),
        ("HuaweiCloud", "deepseek-v4-flash", "enabled", "max", {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
        ("HuaweiCloud", "deepseek-v4-pro", "enabled", "low", {"thinking": {"type": "disabled"}}),
        ("Qiniu", "qwen3-32b", None, "", {}),
        ("Qiniu", "qwen3-32b", "enabled", "", {"enable_thinking": True}),
        ("Qiniu", "qwen3-32b", "enabled", "none", {"enable_thinking": False}),
        ("Qiniu", "qwen3-max", "enabled", "", {}),
        ("Qiniu", "deepseek/deepseek-v4-flash", "enabled", "medium", {"thinking": {"type": "enabled"}, "reasoning_effort": "medium"}),
        ("Qiniu", "deepseek/deepseek-v4-flash", "enabled", "max", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ],
)
@pytest.mark.asyncio
async def test_regional_thinking_only_uses_declared_transport(factory: str, name: str, mode: str | None, effort: str, expected: dict[str, object]) -> None:
    driver = ChatModel[factory]("fixture", name)
    conf = {"temperature": 0, "thinking": mode, "reasoning_effort": effort}
    try:
        result = driver._clean_conf(conf)
        assert result == {"temperature": 0, **({"extra_body": expected} if expected else {})}
        assert conf == {"temperature": 0, "thinking": mode, "reasoning_effort": effort}
    finally:
        driver.client.close()
        await driver.async_client.close()


def test_hunyuan_catalog_regions_and_active_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.llm import EmbeddingModel

    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    raw = json.loads((Path(__file__).resolve().parents[2] / "configs/models/hunyuan.json").read_text())
    provider = raw["name"]
    rows = public_catalog(provider)
    assert provider in ChatModel and provider in CvModel and provider in EmbeddingModel
    assert len(rows) == len(raw["models"]) == 35
    expected = {item["name"]: ({"image2text" if m == "vision" else m for m in item["model_types"]}, item["max_tokens"]) for item in raw["models"]}
    assert {r.model_name: (set(r.model_types), r.max_tokens) for r in rows} == expected
    assert sum("image2text" in r.model_types for r in rows) == 5
    assert sum("embedding" in r.model_types for r in rows) == 4
    urls = provider_urls(provider)
    assert len(urls) == 4 and urls == raw["url"]
    assert provider_transport(provider, "fixture", "", "")[1] == urls["default"]
    for region, endpoint in urls.items():
        assert normalize_model_transport({"llm_factory": provider, "region": region, "api_key": "fixture"})["api_base"] == endpoint
        assert provider_transport(provider, "fixture", endpoint, region)[1] == endpoint
        assert provider_transport(provider, "fixture", "https://private.invalid/v1", region)[1] == "https://private.invalid/v1"
        with pytest.raises(ValueError, match="region"):
            provider_transport(provider, "fixture", next(url for url in urls.values() if url != endpoint), region)
    with pytest.raises(ValueError, match="region"):
        provider_transport(provider, "fixture", "", "unknown")
