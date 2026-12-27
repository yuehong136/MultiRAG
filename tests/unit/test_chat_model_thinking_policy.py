#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#

import pytest

from core.llm import SupportedLiteLLMProvider
from core.llm.chat import _apply_model_family_policies, _move_litellm_provider_body_fields
from tests.support.openai_http import intercept_chat


def test_qwen3_uses_system_disabled_default() -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "qwen3-plus",
        backend="base",
        gen_conf={},
        request_kwargs={},
    )

    assert gen_conf == {}
    assert kwargs["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}


def test_qwen3_can_enable_thinking_explicitly() -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "qwen3-plus",
        backend="base",
        gen_conf={"thinking": "enabled", "temperature": 0.2},
        request_kwargs={"extra_body": {"seed": 1}},
    )

    assert gen_conf == {"temperature": 0.2}
    assert kwargs["extra_body"] == {"seed": 1, "chat_template_kwargs": {"enable_thinking": True}}


@pytest.mark.parametrize(
    "provider",
    [SupportedLiteLLMProvider.Tongyi_Qianwen, SupportedLiteLLMProvider.Dashscope],
)
def test_qwen3_litellm_provider_uses_provider_field(provider: SupportedLiteLLMProvider) -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "qwen3-max",
        backend="litellm",
        provider=provider,
        gen_conf={"thinking": "disabled"},
        request_kwargs={},
    )

    assert kwargs == {}
    assert gen_conf["enable_thinking"] is False


def test_kimi_thinking_maps_to_moonshot_payload() -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "kimi-k2.6-preview",
        backend="litellm",
        provider=SupportedLiteLLMProvider.Moonshot,
        gen_conf={"thinking": "disabled", "temperature": 0.6},
        request_kwargs={},
    )

    assert kwargs == {}
    assert gen_conf["thinking"] == {"type": "disabled"}
    assert "temperature" not in gen_conf


def test_moonshot_explicit_thinking_does_not_require_exact_kimi_model_name() -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "kimi-latest",
        backend="litellm",
        provider=SupportedLiteLLMProvider.Moonshot,
        gen_conf={"thinking": "disabled"},
        request_kwargs={},
    )

    assert kwargs == {}
    assert gen_conf["thinking"] == {"type": "disabled"}


def test_kimi_keeps_provider_default_when_unspecified() -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "kimi-k2.5-preview",
        backend="litellm",
        provider=SupportedLiteLLMProvider.Moonshot,
        gen_conf={"temperature": 0.6},
        request_kwargs={},
    )

    assert kwargs == {}
    assert "thinking" not in gen_conf
    assert "temperature" not in gen_conf
    assert gen_conf["top_p"] == 0.95
    assert gen_conf["n"] == 1
    assert gen_conf["presence_penalty"] == 0.0
    assert gen_conf["frequency_penalty"] == 0.0


def test_glm_keeps_provider_default_when_unspecified() -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "glm-4.7",
        backend="litellm",
        provider=SupportedLiteLLMProvider.ZHIPU_AI,
        gen_conf={},
        request_kwargs={},
    )

    assert kwargs == {}
    assert gen_conf == {}


def test_glm_thinking_maps_to_zhipu_payload() -> None:
    gen_conf, kwargs = _apply_model_family_policies(
        "glm-4.7",
        backend="litellm",
        provider=SupportedLiteLLMProvider.ZHIPU_AI,
        gen_conf={"thinking": "enabled"},
        request_kwargs={},
    )

    assert kwargs == {}
    assert gen_conf["thinking"] == {"type": "enabled"}


def test_litellm_provider_body_fields_move_to_extra_body_before_drop_params() -> None:
    completion_args = {
        "model": "kimi-latest",
        "messages": [],
        "thinking": {"type": "disabled"},
        "temperature": 0.2,
    }

    _move_litellm_provider_body_fields(SupportedLiteLLMProvider.Moonshot, completion_args)

    assert completion_args["extra_body"]["thinking"] == {"type": "disabled"}
    assert "thinking" not in completion_args
    assert completion_args["temperature"] == 0.2


def test_litellm_provider_body_fields_preserve_existing_extra_body() -> None:
    completion_args = {
        "model": "qwen3-max",
        "messages": [],
        "enable_thinking": False,
        "extra_body": {"seed": 1},
    }

    _move_litellm_provider_body_fields(SupportedLiteLLMProvider.Tongyi_Qianwen, completion_args)

    assert completion_args["extra_body"] == {"seed": 1, "enable_thinking": False}
    assert "enable_thinking" not in completion_args


@pytest.mark.parametrize("provider,model_name", [("Moonshot", "kimi-k2.6"), ("ZHIPU-AI", "glm-4.7"), ("Tongyi-Qianwen", "qwen3-plus"), ("VLLM", "qwen3-8b"), ("OpenAI-API-Compatible", "qwen3-8b")])
@pytest.mark.parametrize("mode", ["disabled", "enabled"])
async def test_agent_mode_on_sdk_wire(monkeypatch: pytest.MonkeyPatch, provider: str, model_name: str, mode: str) -> None:
    import json
    from typing import Any

    import httpx

    from agent.component.agent_with_tools import AgentParam
    from core.llm import ChatModel

    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "answer",
                "model": model_name,
                "object": "chat.completion",
                "created": 1,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            },
            request=request,
        )

    intercept_chat(monkeypatch, respond)
    param = AgentParam()
    param.update({"thinking": mode})
    model = ChatModel[provider]("fixture", model_name, "https://fixture.invalid/v1", provider=provider, max_retries=0)
    assert (await model.async_chat("", [{"role": "user", "content": "Reply OK"}], param.gen_conf()))[0] == "OK"
    assert len(sent) == 1
    if provider in {"VLLM", "OpenAI-API-Compatible"}:
        assert sent[0]["chat_template_kwargs"] == {"enable_thinking": mode == "enabled"}
        assert "enable_thinking" not in sent[0] and "thinking" not in sent[0]
    elif provider == "Tongyi-Qianwen":
        assert sent[0]["enable_thinking"] is (mode == "enabled")
    else:
        assert sent[0]["thinking"] == {"type": mode}


@pytest.mark.parametrize("mode", [None, "disabled", "enabled"])
async def test_qwen3_compatible_stream_thinking_on_sdk_wire(monkeypatch: pytest.MonkeyPatch, mode: str | None) -> None:
    import json
    from typing import Any

    import httpx

    from core.llm import ChatModel

    sent: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        sent.append(json.loads(request.content))
        event = {"id": "answer", "model": "QwEn3-8b", "object": "chat.completion.chunk", "created": 1, "choices": [{"index": 0, "delta": {"content": "summary"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n", headers={"Content-Type": "text/event-stream"}, request=request)

    intercept_chat(monkeypatch, respond)
    model = ChatModel["OpenAI-API-Compatible"]("fixture", "QwEn3-8b", "https://fixture.invalid/v1", provider="OpenAI-API-Compatible", max_retries=0)
    config: dict[str, Any] = {"temperature": 0}
    if mode:
        config["thinking"] = mode
    parts = [item async for item in model.async_chat_streamly("system", [{"role": "user", "content": "Reply OK"}], config)]
    assert "summary" in parts and len(sent) == 1
    assert sent[0]["stream"] and sent[0]["temperature"] == 0
    assert sent[0]["chat_template_kwargs"] == {"enable_thinking": mode == "enabled"}
    assert "enable_thinking" not in sent[0] and "thinking" not in sent[0]
