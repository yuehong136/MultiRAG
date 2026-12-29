"""Model controls are scoped to the compiled operations, even on a shared bundle."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.advanced_rag.knowlege_compile import dataset_nav, structure, wiki
from core.advanced_rag.knowlege_compile._common import knowledge_compile_gen_conf
from core.llm.chat import LiteLLMBase, SupportedLiteLLMProvider


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("deepseek-v4-flash", {"max_completion_tokens": 32768, "extra_body": {"cache": True, "thinking": {"type": "disabled"}}}),
        ("Qwen3-Max", {"enable_thinking": False}),
        ("qwen3.8-max-preview", {"enable_thinking": True}),
        ("QWEN3.8-2.4T-A95B", {"enable_thinking": True}),
        ("gpt-6-sol", {"reasoning_effort": "none"}),
        ("gpt-6.2-sol", {}),
        ("gpt-6.3-astra", {}),
        ("unknown", {}),
    ],
)
def test_model_controls_are_per_request(model: str, expected: dict[str, Any]) -> None:
    model_ref = SimpleNamespace(model_config={"llm_name": model, "llm_factory": "OpenAI"}, llm_name="ignored")
    initial: dict[str, Any] = {"temperature": 0.2, "extra_body": {"cache": True}}
    result = knowledge_compile_gen_conf(model_ref, initial)
    assert result == {**initial, **expected} and result is not initial
    assert initial == {"temperature": 0.2, "extra_body": {"cache": True}}
    assert knowledge_compile_gen_conf(model_ref, result) == result


@pytest.mark.parametrize(("name", "expected"), [("qwen3-32b", False), ("qwen3-max-preview", True), ("Qwen3.8-2.4T-A95B", True)])
async def test_compilation_switch_reaches_real_dashscope_cleanup(name: str, expected: bool) -> None:
    calls = []
    driver = LiteLLMBase.__new__(LiteLLMBase)
    driver.model_name = name
    driver.provider = SupportedLiteLLMProvider.Dashscope

    async def send(system: str, messages: list[Any], gen_conf: dict[str, Any]) -> str:
        calls.append(driver._clean_conf(gen_conf))
        return "success"

    chat = SimpleNamespace(llm_name=name, async_chat=send, max_length=8192)
    pooled = structure.LLMCallPool(2).wrap(chat, priority=1)
    await asyncio.gather(
        dataset_nav._llm_merge(chat, "one", "two"),
        dataset_nav._llm_create_summary(chat, ["one", "two"]),
        wiki._wiki_chat_text(chat, "topic", "content", 0.2, 2),
        pooled.async_chat("topic", [], {"temperature": 0.3, "thinking": "disabled"}),
    )
    assert len(calls) == 4
    assert all(config["enable_thinking"] is expected for config in calls)
    assert sorted(config["temperature"] for config in calls) == [0.1, 0.1, 0.2, 0.3]


async def test_task_cancel_does_not_change_the_next_chat() -> None:
    shared = SimpleNamespace(model_config={"llm_name": "deepseek-v4-pro"}, async_chat=AsyncMock(side_effect=[asyncio.CancelledError(), "ok"]))
    worker = structure.LLMCallPool(1).wrap(shared, priority=1)
    with pytest.raises(asyncio.CancelledError):
        await worker.async_chat("", [])
    assert shared.async_chat.call_args.kwargs["gen_conf"] == {"max_completion_tokens": 32768, "extra_body": {"thinking": {"type": "disabled"}}}
    assert await shared.async_chat("", [], gen_conf={}) == "ok"
    assert shared.async_chat.call_args.kwargs["gen_conf"] == {}
