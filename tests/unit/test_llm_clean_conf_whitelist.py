"""Internal assistant metadata never reaches completion providers."""

from copy import deepcopy
from typing import Any

import pytest

from core.llm.chat import Base, LiteLLMBase


@pytest.mark.parametrize("model_class", [Base, LiteLLMBase])
def test_clean_conf_drops_internal_metadata_and_keeps_zero_extensions(model_class: type[Base] | type[LiteLLMBase]) -> None:
    model = model_class.__new__(model_class)
    model.model_name = "fixture"
    if isinstance(model, LiteLLMBase):
        model.provider = "OpenAI"
    generation: dict[str, Any] = {
        "temperature": 0,
        "top_p": 0,
        "presence_penalty": 0,
        "frequency_penalty": 0,
        "seed": 0,
        "tools": [{"type": "function", "function": {"name": "search"}}],
        "response_format": {"type": "json_object"},
    }
    conf = {**deepcopy(generation), "model_type": "chat", "llm_id": "internal", "parameter": "internal", "icon": "internal", "foo": "internal", "max_tokens": 10}
    original = deepcopy(conf)
    assert model._clean_conf(conf) == generation
    assert conf == original


def test_litellm_preserves_reasoning_and_minimax_query_options() -> None:
    model = LiteLLMBase.__new__(LiteLLMBase)
    model.model_name, model.provider = "fixture", "MiniMax"
    conf = {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "high",
        "extra_body": {"enabled": True},
        "extra_query": {"GroupId": "fixture"},
        "extra_headers": {"X-Fixture": "value"},
        "model_type": "chat",
    }
    original = deepcopy(conf)
    assert model._clean_conf(conf) == {key: value for key, value in conf.items() if key != "model_type"}
    assert conf == original


@pytest.mark.parametrize(
    "model_name,conf,expected",
    [
        ("qwen/qwen3-8b", {}, False),
        ("qwen/qwen3-8b", {"extra_body": {"enable_thinking": True, "limit": 0}}, True),
        ("qwen/qwen3-8b", {"thinking": True}, True),
        ("qwen/qwen3-8b", {"thinking": {"type": "disabled"}}, False),
        ("other", {"thinking": False}, False),
        ("other", {"thinking": True, "extra_body": {"enable_thinking": False, "limit": 0}}, False),
        ("other", {}, None),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_siliconflow_thinking_at_completion_boundary(monkeypatch: pytest.MonkeyPatch, model_name: str, conf: dict[str, Any], expected: bool | None, stream: bool) -> None:
    from collections.abc import AsyncIterator
    from types import SimpleNamespace

    from core.llm import ChatModel, chat

    seen: list[dict[str, Any]] = []

    async def chunks() -> AsyncIterator[Any]:
        yield SimpleNamespace(choices=[])

    async def complete(**kwargs: Any) -> Any:
        seen.append(kwargs)
        return chunks() if stream else SimpleNamespace(choices=[])

    monkeypatch.setattr(chat.litellm, "acompletion", complete)
    model = ChatModel["SILICONFLOW"]("controlled", model_name, provider="SILICONFLOW", max_retries=0)
    original = deepcopy(conf)
    history = [{"role": "user", "content": "test"}]
    if stream:
        async for _ in model.async_chat_streamly("", history, conf):
            pass
    else:
        await model.async_chat("", history, conf)
    assert len(seen) == 1
    assert "thinking" not in seen[0]
    body = seen[0].get("extra_body", {})
    if expected is None:
        assert "enable_thinking" not in body
    else:
        assert body["enable_thinking"] is expected
    if "extra_body" in original:
        assert body["limit"] == 0
    assert conf == original


def test_siliconflow_tool_options_preserve_template_and_validate_boolean() -> None:
    model = LiteLLMBase("controlled", "Qwen3", provider="SILICONFLOW")
    options = model._construct_completion_args([], stream=True, tools=True, thinking={"type": "enabled"}, chat_template_kwargs={"limit": 0})
    assert "thinking" not in options
    assert options["extra_body"] == {"enable_thinking": True, "chat_template_kwargs": {"limit": 0}}
    with pytest.raises(ValueError, match="enable_thinking"):
        model._construct_completion_args([], stream=False, tools=True, extra_body={"enable_thinking": "false"})
