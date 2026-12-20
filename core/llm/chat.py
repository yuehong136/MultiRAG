#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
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
import asyncio
import inspect
import json
import logging
import os
import random
import re
import time
from abc import ABC
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import aclosing, asynccontextmanager, closing
from copy import deepcopy
from enum import StrEnum
from typing import Any

import httpx2
import json_repair
import litellm
import openai
from openai import AsyncOpenAI, OpenAI

from common.exceptions import ToolError, tool_failure_text
from common.llm_request_context import current_llm_user
from common.misc_utils import thread_pool_exec
from common.token_utils import ChatTokens, chat_tokens_from_response, num_tokens_from_string, total_token_count_from_response
from common.url_utils import append_path_segment, ensure_api_version, strip_trailing_segment
from common.volc_auth import decode_volc_key
from core.llm import FACTORY_DEFAULT_BASE_URL, LITELLM_PROVIDER_PREFIX, SupportedLiteLLMProvider
from core.llm.async_stream import iterate_owned_stream
from core.llm.chat_model.minimax_auth import decode_minimax_key, minimax_request_options
from core.llm.chat_model.tool_history import ToolHistoryMixin, ToolResult
from core.llm.model_policies import apply_claude_sampling_policy, uses_modern_openai_parameters
from core.llm.openrouter_auth import decode_openrouter_key
from core.llm.replicate_auth import normalize_replicate_key, replicate_session
from core.llm.tool_decorator import resolve_tool_binding
from core.llm.vertex_auth import vertex_credentials, vertex_request_error
from core.nlp import is_chinese, is_english


class LLMErrorCode(StrEnum):
    ERROR_RATE_LIMIT = "RATE_LIMIT_EXCEEDED"
    ERROR_AUTHENTICATION = "AUTH_ERROR"
    ERROR_INVALID_REQUEST = "INVALID_REQUEST"
    ERROR_SERVER = "SERVER_ERROR"
    ERROR_TIMEOUT = "TIMEOUT"
    ERROR_CONNECTION = "CONNECTION_ERROR"
    ERROR_MODEL = "MODEL_ERROR"
    ERROR_MAX_ROUNDS = "ERROR_MAX_ROUNDS"
    ERROR_CONTENT_FILTER = "CONTENT_FILTERED"
    ERROR_QUOTA = "QUOTA_EXCEEDED"
    ERROR_MAX_RETRIES = "MAX_RETRIES_EXCEEDED"
    ERROR_GENERIC = "GENERIC_ERROR"


class ReActMode(StrEnum):
    FUNCTION_CALL = "function_call"
    REACT = "react"


ERROR_PREFIX = "**ERROR**"
LENGTH_NOTIFICATION_CN = "······\n由于大模型的上下文窗口大小限制，回答已经被大模型截断。"
LENGTH_NOTIFICATION_EN = "...\nThe answer is truncated by your chosen LLM due to its limitation on context length."


# Only completion options may leave the assistant configuration boundary.
ALLOWED_GEN_CONF_KEYS = frozenset(
    {
        "temperature",
        "max_completion_tokens",
        "top_p",
        "stream",
        "stream_options",
        "stop",
        "n",
        "presence_penalty",
        "frequency_penalty",
        "functions",
        "function_call",
        "logit_bias",
        "user",
        "response_format",
        "seed",
        "tools",
        "tool_choice",
        "logprobs",
        "top_logprobs",
        "extra_headers",
    }
)
LITELLM_ALLOWED_GEN_CONF_KEYS = ALLOWED_GEN_CONF_KEYS | frozenset({"thinking", "enable_thinking", "reasoning_effort", "extra_body", "extra_query"})


def _apply_model_family_policies(
    model_name: str,
    *,
    backend: str,
    provider: "SupportedLiteLLMProvider | str | None" = None,
    gen_conf: dict[str, Any] | None = None,
    request_kwargs: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    model_name_lower = (model_name or "").lower()
    sanitized_gen_conf = deepcopy(gen_conf) if gen_conf else {}
    sanitized_kwargs = dict(request_kwargs) if request_kwargs else {}

    def _thinking_type() -> str | None:
        value = sanitized_gen_conf.get("thinking")
        if isinstance(value, dict):
            value = value.get("type")
        if value in ("enabled", "disabled"):
            return str(value)
        enabled = sanitized_gen_conf.get("enable_thinking")
        if isinstance(enabled, bool):
            return "enabled" if enabled else "disabled"
        return None

    def _pop_thinking_controls() -> None:
        sanitized_gen_conf.pop("thinking", None)
        sanitized_gen_conf.pop("enable_thinking", None)

    # Canvas mode strings can include future selectors. Only send controls
    # supported by the driver, preserving native structured options.
    mode = sanitized_gen_conf.get("thinking")
    if isinstance(mode, str) and mode not in ("enabled", "disabled"):
        sanitized_gen_conf.pop("thinking")
    thinking_type = _thinking_type()
    if "qwen3" in model_name_lower and provider != SupportedLiteLLMProvider.SILICONFLOW:
        _pop_thinking_controls()
        enabled = thinking_type == "enabled"
        if backend == "litellm" and provider in {SupportedLiteLLMProvider.Tongyi_Qianwen, SupportedLiteLLMProvider.Dashscope}:
            sanitized_gen_conf["enable_thinking"] = enabled
        else:
            target = sanitized_gen_conf if backend == "litellm" else sanitized_kwargs
            body = dict(target.get("extra_body") or {})
            # vLLM and compatible endpoints read this switch from the
            # template arguments. A top-level flag is silently ignored.
            template = dict(body.get("chat_template_kwargs") or {})
            previous = body.pop("enable_thinking", False)
            if thinking_type:
                template["enable_thinking"] = enabled
            else:
                template.setdefault("enable_thinking", previous)
            body["chat_template_kwargs"] = template
            target["extra_body"] = body

    if backend == "base":
        return sanitized_gen_conf, sanitized_kwargs

    if backend == "litellm":
        if provider in {SupportedLiteLLMProvider.Anthropic, SupportedLiteLLMProvider.Bedrock}:
            apply_claude_sampling_policy(model_name_lower, sanitized_gen_conf, sanitized_kwargs)

        if provider in {SupportedLiteLLMProvider.OpenAI, SupportedLiteLLMProvider.Azure_OpenAI} and uses_modern_openai_parameters(model_name_lower):
            modern_limit = "max_completion_tokens" in sanitized_gen_conf or "max_completion_tokens" in sanitized_kwargs
            for options in (sanitized_gen_conf, sanitized_kwargs):
                if "max_tokens" in options:
                    legacy_limit = options.pop("max_tokens")
                    if not modern_limit:
                        options["max_completion_tokens"] = legacy_limit
            for key in ("temperature", "top_p", "logprobs", "top_logprobs"):
                sanitized_gen_conf.pop(key, None)
                sanitized_kwargs.pop(key, None)

        if provider == SupportedLiteLLMProvider.HunYuan:
            for key in ("presence_penalty", "frequency_penalty"):
                sanitized_gen_conf.pop(key, None)
        elif provider == SupportedLiteLLMProvider.Moonshot:
            # Explicit legacy reasoning callers already depend on the Kimi sampling pair.
            legacy = sanitized_gen_conf.pop("reasoning", None) if not thinking_type else None
            if isinstance(legacy, bool):
                thinking_type = "enabled" if legacy else "disabled"
            if thinking_type:
                _pop_thinking_controls()
                sanitized_gen_conf["thinking"] = {"type": thinking_type}
            if thinking_type or "kimi-k2.5" in model_name_lower or "kimi-k2.6" in model_name_lower:
                if isinstance(legacy, bool):
                    sanitized_gen_conf["temperature"] = 1.0 if legacy else 0.6
                else:
                    sanitized_gen_conf.pop("temperature", None)
                sanitized_gen_conf.update(top_p=0.95, n=1, presence_penalty=0.0, frequency_penalty=0.0)
        elif provider == SupportedLiteLLMProvider.ZHIPU_AI and "glm" in model_name_lower and thinking_type:
            _pop_thinking_controls()
            sanitized_gen_conf["thinking"] = {"type": thinking_type}
        elif provider == SupportedLiteLLMProvider.SILICONFLOW:
            if "kimi-k2.5" in model_name_lower or "kimi-k2.6" in model_name_lower:
                thinking_type = thinking_type or ("enabled" if sanitized_gen_conf.pop("reasoning", True) else "disabled")
                sanitized_gen_conf.update(temperature=1.0 if thinking_type == "enabled" else 0.6, top_p=0.95, n=1, presence_penalty=0.0, frequency_penalty=0.0)
            if thinking_type:
                _pop_thinking_controls()
                sanitized_gen_conf["thinking"] = {"type": thinking_type}
        elif isinstance(sanitized_gen_conf.get("thinking"), str):
            # The Agent selector is not a generic provider parameter. Native
            # structured thinking options (e.g. Anthropic budgets) are separate.
            sanitized_gen_conf.pop("thinking")

        return sanitized_gen_conf, sanitized_kwargs

    return sanitized_gen_conf, sanitized_kwargs


def _move_litellm_provider_body_fields(provider: SupportedLiteLLMProvider | str | None, completion_args: dict[str, Any]) -> dict[str, Any]:
    """Keep provider extensions through LiteLLM drop_params without mutating caller-owned bodies."""
    key = {
        SupportedLiteLLMProvider.Tongyi_Qianwen: "enable_thinking",
        SupportedLiteLLMProvider.Dashscope: "enable_thinking",
        SupportedLiteLLMProvider.Moonshot: "thinking",
        SupportedLiteLLMProvider.ZHIPU_AI: "thinking",
    }.get(provider)
    if key and key in completion_args:
        completion_args["extra_body"] = {**(completion_args.get("extra_body") or {}), key: completion_args.pop(key)}
    return completion_args


def _parse_tool_arguments(name: str, raw: str) -> dict[str, Any]:
    arguments = json_repair.loads(raw)
    if not isinstance(arguments, dict):
        raise ToolError(f"Tool arguments for {name} must be a JSON object, got {type(arguments).__name__}", code="invalid_arguments")
    return arguments


def _chat_template_request_options(options: dict[str, Any]) -> dict[str, Any]:
    """Encode template overrides in the OpenAI-compatible extension body."""
    result = dict(options)
    value = result.pop("chat_template_kwargs", None)
    if value is not None:
        if not isinstance(value, dict):
            raise ValueError("chat_template_kwargs must be a JSON object or null.")
        body = deepcopy(result.get("extra_body") or {})
        body["chat_template_kwargs"] = {**(body.get("chat_template_kwargs") or {}), **deepcopy(value)}
        result["extra_body"] = body
    return result


class _StreamUsage:
    """Providers may send cumulative usage repeatedly, or only on the last chunk."""

    def __init__(self) -> None:
        self.snapshot = ChatTokens(0)
        self.estimate = 0

    def observe(self, chunk: Any) -> None:
        self.snapshot = chat_tokens_from_response(chunk) or self.snapshot

    def count_content(self, chunk: Any, content: str, *, tool_round: bool = False) -> None:
        if not self.snapshot:
            count = total_token_count_from_response(chunk)
            if tool_round and count:
                self.estimate = count
            else:
                self.estimate += count or num_tokens_from_string(content)

    def total(self) -> ChatTokens:
        return self.snapshot or ChatTokens(self.estimate)


class Base(ToolHistoryMixin, ABC):
    _use_openai_clients = True

    def __init__(self, key: Any, model_name: str, base_url: str | None, **kwargs: Any) -> None:
        if self._use_openai_clients:
            timeout = int(os.environ.get("LLM_TIMEOUT_SECONDS", 600))
            self.client = OpenAI(api_key=key, base_url=base_url, timeout=timeout)
            self.async_client = AsyncOpenAI(api_key=key, base_url=base_url, timeout=timeout)
        self.model_name = model_name
        # Configure retry parameters
        self.max_retries = kwargs.get("max_retries", int(os.environ.get("LLM_MAX_RETRIES", 5)))
        self.base_delay = kwargs.get("retry_interval", float(os.environ.get("LLM_BASE_DELAY", 2.0)))
        self.max_rounds = kwargs.get("max_rounds", 5)
        self.is_tools = False
        self.tools = []
        self.toolcall_sessions = {}

    def _get_delay(self):
        return self.base_delay * random.uniform(10, 150)

    def _classify_error(self, error):
        error_str = str(error).lower()

        keywords_mapping = [
            (["quota", "capacity", "credit", "billing", "balance", "欠费"], LLMErrorCode.ERROR_QUOTA),
            (["rate limit", "429", "tpm limit", "too many requests", "requests per minute"], LLMErrorCode.ERROR_RATE_LIMIT),
            (["auth", "key", "apikey", "401", "forbidden", "permission"], LLMErrorCode.ERROR_AUTHENTICATION),
            (["invalid", "bad request", "400", "format", "malformed", "parameter"], LLMErrorCode.ERROR_INVALID_REQUEST),
            (["server", "503", "502", "504", "500", "unavailable"], LLMErrorCode.ERROR_SERVER),
            (["timeout", "timed out"], LLMErrorCode.ERROR_TIMEOUT),
            (["connect", "network", "unreachable", "dns"], LLMErrorCode.ERROR_CONNECTION),
            (["filter", "content", "policy", "blocked", "safety", "inappropriate"], LLMErrorCode.ERROR_CONTENT_FILTER),
            (["model", "not found", "does not exist", "not available"], LLMErrorCode.ERROR_MODEL),
            (["max rounds"], LLMErrorCode.ERROR_MODEL),
        ]
        for words, code in keywords_mapping:
            if re.search("({})".format("|".join(words)), error_str):
                return code

        return LLMErrorCode.ERROR_GENERIC

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        gen_conf, request_options = _apply_model_family_policies(
            self.model_name,
            backend="base",
            gen_conf=gen_conf,
        )

        if "max_tokens" in gen_conf:
            del gen_conf["max_tokens"]

        gen_conf = {k: v for k, v in gen_conf.items() if k in ALLOWED_GEN_CONF_KEYS}
        return {**gen_conf, **request_options}

    async def _async_chat_streamly(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[tuple[str, int]]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        logging.info("[HISTORY STREAMLY]" + json.dumps(history, ensure_ascii=False, indent=4))
        reasoning_start = False

        request_kwargs = {"model": self.model_name, "messages": history, "stream": True, **gen_conf}
        stop = kwargs.get("stop")
        if stop:
            request_kwargs["stop"] = stop

        request_kwargs = _chat_template_request_options({**request_kwargs, "chat_template_kwargs": kwargs.get("chat_template_kwargs")})
        response = await self.async_client.chat.completions.create(**request_kwargs)

        usage = _StreamUsage()
        async with response:
            async for resp in response:
                usage.observe(resp)
                if not resp.choices:
                    continue
                if not resp.choices[0].delta.content:
                    resp.choices[0].delta.content = ""
                _reasoning = getattr(resp.choices[0].delta, "reasoning_content", None) or getattr(resp.choices[0].delta, "reasoning", None)
                if kwargs.get("with_reasoning", True) and _reasoning:
                    ans = ""
                    if not reasoning_start:
                        reasoning_start = True
                        ans = "<think>"
                    ans += _reasoning + "</think>"
                else:
                    reasoning_start = False
                    ans = resp.choices[0].delta.content

                usage.count_content(resp, resp.choices[0].delta.content)

                finish_reason = resp.choices[0].finish_reason if hasattr(resp.choices[0], "finish_reason") else ""
                if finish_reason == "length":
                    if is_chinese(ans):
                        ans += LENGTH_NOTIFICATION_CN
                    else:
                        ans += LENGTH_NOTIFICATION_EN
                yield ans, 0
        yield "", usage.total()

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        gen_conf = self._clean_conf(gen_conf)
        ans = ""
        total_tokens = 0

        for attempt in range(self.max_retries + 1):
            try:
                async for delta_ans, tol in self._async_chat_streamly(history, gen_conf, **kwargs):
                    ans = delta_ans
                    if isinstance(tol, ChatTokens):
                        total_tokens = tol
                    else:
                        total_tokens += tol
                    if ans or not isinstance(tol, ChatTokens):
                        yield ans

                yield total_tokens
                return
            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    yield e
                    yield total_tokens
                    return

    def _length_stop(self, ans):
        if is_chinese([ans]):
            return ans + LENGTH_NOTIFICATION_CN
        return ans + LENGTH_NOTIFICATION_EN

    @property
    def _retryable_errors(self) -> set[str]:
        return {
            LLMErrorCode.ERROR_RATE_LIMIT,
            LLMErrorCode.ERROR_SERVER,
        }

    def _should_retry(self, error_code: str) -> bool:
        return error_code in self._retryable_errors

    def _exceptions(self, e, attempt) -> str | None:
        logging.exception("OpenAI chat_with_tools")
        # Classify the error
        error_code = self._classify_error(e)
        # max_retries=0（如添加模型时的探测）本就没有重试，报 MAX_RETRIES_EXCEEDED 会盖掉
        # 真正的分类（AUTH_ERROR / INVALID_REQUEST …），把用户往错方向引
        if attempt == self.max_retries and self.max_retries > 0:
            error_code = LLMErrorCode.ERROR_MAX_RETRIES

        # 必须同时看「还有剩余次数」：max_retries=0（探测）时分类仍可能落在可重试集合里，
        # 只判分类会白睡一次 20~300s 的退避、并且一个 chunk 都不 yield（错误被整条吞掉）
        if self._should_retry(error_code) and attempt < self.max_retries:
            delay = self._get_delay()
            logging.warning(f"Error: {error_code}. Retrying in {delay:.2f} seconds... (Attempt {attempt + 1}/{self.max_retries})")
            time.sleep(delay)
            return None

        msg = f"{ERROR_PREFIX}: {error_code} - {e!s}"
        logging.error(f"sync base giving up: {msg}")
        return msg

    async def _exceptions_async(self, e, attempt):
        logging.exception("OpenAI async completion")
        error_code = self._classify_error(e)
        # max_retries=0（如添加模型时的探测）本就没有重试，报 MAX_RETRIES_EXCEEDED 会盖掉
        # 真正的分类（AUTH_ERROR / INVALID_REQUEST …），把用户往错方向引
        if attempt == self.max_retries and self.max_retries > 0:
            error_code = LLMErrorCode.ERROR_MAX_RETRIES

        # 必须同时看「还有剩余次数」：max_retries=0（探测）时分类仍可能落在可重试集合里，
        # 只判分类会白睡一次 20~300s 的退避、并且一个 chunk 都不 yield（错误被整条吞掉）
        if self._should_retry(error_code) and attempt < self.max_retries:
            delay = self._get_delay()
            logging.warning(f"Error: {error_code}. Retrying in {delay:.2f} seconds... (Attempt {attempt + 1}/{self.max_retries})")
            await asyncio.sleep(delay)
            return None

        msg = f"{ERROR_PREFIX}: {error_code} - {e!s}"
        logging.error(f"async base giving up: {msg}")
        return msg

    def _verbose_tool_use(self, name: str, args: dict[str, Any], res: Any) -> str:
        return "<tool_call>" + json.dumps({"name": name, "args": args, "result": str(res) if isinstance(res, Exception) else res}, ensure_ascii=False, indent=2) + "</tool_call>"

    def bind_tools(self, toolcall_session: Any = None, tools: list[Any] | None = None) -> None:
        binding = resolve_tool_binding(toolcall_session, tools)
        if binding is None:
            return
        self.toolcall_session, self.tools = binding
        self.is_tools = bool(self.tools)

    async def async_chat_with_tools(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, *, chat_template_kwargs: dict[str, Any] | None = None) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        gen_conf = self._clean_conf(gen_conf)
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})

        ans = ""
        tk_count = ChatTokens(0)
        hist = deepcopy(history)
        for attempt in range(self.max_retries + 1):
            history = deepcopy(hist)
            try:
                for _ in range(self.max_rounds + 1):
                    logging.info(f"{self.tools=}")
                    response = await self.async_client.chat.completions.create(
                        model=self.model_name, messages=history, tools=self.tools, tool_choice="auto", **_chat_template_request_options({**gen_conf, "chat_template_kwargs": chat_template_kwargs})
                    )
                    tk_count = tk_count.plus(chat_tokens_from_response(response) or total_token_count_from_response(response) or 0)
                    if not response.choices or not response.choices[0].message:
                        raise Exception(f"500 response structure error. Response: {response}")

                    message = response.choices[0].message
                    _reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) or ""
                    if not hasattr(message, "tool_calls") or not message.tool_calls:
                        content = message.content
                        if not content or not content.strip():
                            if not ans.strip():
                                return (
                                    f"{ERROR_PREFIX}: {LLMErrorCode.ERROR_MODEL} - Model returned an empty final answer without tool calls (finish_reason={response.choices[0].finish_reason}).",
                                    tk_count,
                                )
                            content = ""
                        if _reasoning:
                            ans += "<think>" + _reasoning + "</think>"

                        ans += content
                        if response.choices[0].finish_reason == "length":
                            ans = self._length_stop(ans)

                        return ans, tk_count

                    async def _exec_tool(tc: Any) -> ToolResult:
                        name = tc.function.name
                        try:
                            args = _parse_tool_arguments(tc.function.name, tc.function.arguments)
                            if hasattr(self.toolcall_session, "tool_call_async"):
                                result = await self.toolcall_session.tool_call_async(name, args)
                            else:
                                result = await thread_pool_exec(self.toolcall_session.tool_call, name, args)
                            return tc, name, args, result, None
                        except Exception as e:
                            logging.exception(f"Tool call failed: {tc}")
                            return tc, name, {}, None, e

                    logging.info(f"Response tool_calls={response.choices[0].message.tool_calls}")
                    results = await asyncio.gather(*[_exec_tool(tc) for tc in response.choices[0].message.tool_calls])
                    history = self._append_history_batch(history, results, reasoning_content=_reasoning if self._need_reasoning_content_back() else None)
                    for tc, name, args, result, err in results:
                        ans += self._verbose_tool_use(name, args, tool_failure_text(err) if err else result)

                logging.warning(f"Exceed max rounds: {self.max_rounds}")
                history.append({"role": "user", "content": f"Exceed max rounds: {self.max_rounds}"})
                response, token_count = await self._async_chat(history, gen_conf, chat_template_kwargs=chat_template_kwargs)
                ans += response
                tk_count = tk_count.plus(token_count)
                return ans, tk_count
            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    return e, tk_count

        raise AssertionError("Shouldn't be here.")

    async def async_chat_streamly_with_tools(
        self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, *, chat_template_kwargs: dict[str, Any] | None = None
    ) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        gen_conf = self._clean_conf(gen_conf)
        tools = self.tools
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})

        total_tokens = ChatTokens(0)
        hist = deepcopy(history)

        for attempt in range(self.max_retries + 1):
            history = deepcopy(hist)
            try:
                for _ in range(self.max_rounds + 1):
                    reasoning_start = False
                    reasoning_content = ""
                    logging.info(f"{tools=}")

                    response = await self.async_client.chat.completions.create(
                        model=self.model_name,
                        messages=history,
                        stream=True,
                        tools=tools,
                        tool_choice="auto",
                        **_chat_template_request_options({**gen_conf, "chat_template_kwargs": chat_template_kwargs}),
                    )

                    final_tool_calls = {}
                    answer = ""

                    async with response:
                        usage = _StreamUsage()
                        async for resp in response:
                            usage.observe(resp)
                            if not hasattr(resp, "choices") or not resp.choices:
                                continue

                            delta = resp.choices[0].delta
                            _reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None) or ""
                            if self._need_reasoning_content_back():
                                reasoning_content += _reasoning

                            if hasattr(delta, "tool_calls") and delta.tool_calls:
                                for tool_call in delta.tool_calls:
                                    index = tool_call.index
                                    if index not in final_tool_calls:
                                        if not tool_call.function.arguments:
                                            tool_call.function.arguments = ""
                                        final_tool_calls[index] = tool_call
                                    else:
                                        final_tool_calls[index].function.arguments += tool_call.function.arguments or ""

                            if not hasattr(delta, "content") or delta.content is None:
                                delta.content = ""

                            if getattr(delta, "tool_calls", None) and not delta.content and not _reasoning:
                                continue
                            if _reasoning:
                                ans = ""
                                if not reasoning_start:
                                    reasoning_start = True
                                    ans = "<think>"
                                ans += _reasoning + "</think>"
                                yield ans
                                if delta.content:
                                    reasoning_start = False
                                    answer += delta.content
                                    yield delta.content
                            else:
                                reasoning_start = False
                                answer += delta.content
                                yield delta.content

                            usage.count_content(resp, delta.content, tool_round=True)

                            finish_reason = getattr(resp.choices[0], "finish_reason", "")
                            if finish_reason == "length":
                                yield self._length_stop("")

                    total_tokens = total_tokens.plus(usage.total())
                    if answer and not final_tool_calls:
                        yield total_tokens
                        return

                    async def _exec_tool(tc: Any) -> ToolResult:
                        name = tc.function.name
                        try:
                            args = _parse_tool_arguments(tc.function.name, tc.function.arguments)
                            if hasattr(self.toolcall_session, "tool_call_async"):
                                result = await self.toolcall_session.tool_call_async(name, args)
                            else:
                                result = await thread_pool_exec(self.toolcall_session.tool_call, name, args)
                            return tc, name, args, result, None
                        except Exception as e:
                            logging.exception(f"Tool call failed: {tc}")
                            return tc, name, {}, None, e

                    tcs = list(final_tool_calls.values())
                    logging.info(f"[ToolLoop] executing {len(tcs)} tool(s): {[tc.function.name for tc in tcs]}")
                    for tc in tcs:
                        try:
                            args = _parse_tool_arguments(tc.function.name, tc.function.arguments)
                        except Exception:
                            args = {}
                        yield self._verbose_tool_use(tc.function.name, args, "Begin to call...")
                    results = await asyncio.gather(*[_exec_tool(tc) for tc in tcs])
                    history = self._append_history_batch(history, results, reasoning_content=reasoning_content if self._need_reasoning_content_back() else None)
                    for tc, name, args, result, err in results:
                        yield self._verbose_tool_use(name, args, tool_failure_text(err) if err else result)

                logging.warning(f"Exceed max rounds: {self.max_rounds}")
                history.append({"role": "user", "content": f"Exceed max rounds: {self.max_rounds}"})

                response = await self.async_client.chat.completions.create(
                    model=self.model_name, messages=history, stream=True, tools=tools, tool_choice="auto", **_chat_template_request_options({**gen_conf, "chat_template_kwargs": chat_template_kwargs})
                )

                async with response:
                    usage = _StreamUsage()
                    async for resp in response:
                        usage.observe(resp)
                        if not hasattr(resp, "choices") or not resp.choices:
                            continue
                        delta = resp.choices[0].delta
                        if not hasattr(delta, "content") or delta.content is None:
                            continue
                        usage.count_content(resp, delta.content, tool_round=True)
                        yield delta.content

                yield total_tokens.plus(usage.total())
                return

            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    logging.error(f"async_chat_streamly failed: {e}")
                    yield e
                    yield total_tokens
                    return

        raise AssertionError("Shouldn't be here.")

    async def _async_chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        logging.info("[HISTORY]" + json.dumps(history, ensure_ascii=False, indent=2))
        if self.model_name.lower().find("qwq") >= 0:
            logging.info(f"[INFO] {self.model_name} detected as reasoning model, using async_chat_streamly")

            final_ans = ""
            tol_token = 0
            async for delta, tol in self._async_chat_streamly(history, gen_conf, with_reasoning=False, **kwargs):
                tol_token = tol if isinstance(tol, ChatTokens) else tol_token + tol
                if delta.startswith("<think>") or delta.endswith("</think>"):
                    continue
                final_ans += delta

            if len(final_ans.strip()) == 0:
                final_ans = "**ERROR**: Empty response from reasoning model"

            return final_ans.strip(), tol_token

        if "extra_body" in gen_conf and "extra_body" in kwargs:
            kwargs["extra_body"] = {**gen_conf["extra_body"], **kwargs["extra_body"]}
        request_options = _chat_template_request_options({**gen_conf, **kwargs})
        response = await self.async_client.chat.completions.create(model=self.model_name, messages=history, **request_options)

        tokens = chat_tokens_from_response(response) or total_token_count_from_response(response) or 0
        if not response.choices or not response.choices[0].message or not response.choices[0].message.content:
            return "", tokens
        ans = response.choices[0].message.content.strip()
        if response.choices[0].finish_reason == "length":
            ans = self._length_stop(ans)
        return ans, tokens

    async def async_chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        gen_conf = self._clean_conf(gen_conf)

        for attempt in range(self.max_retries + 1):
            try:
                return await self._async_chat(history, gen_conf, **kwargs)
            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    return e, 0
        raise AssertionError("Shouldn't be here.")


class XinferenceChat(Base):
    _FACTORY_NAME = "Xinference"

    def __init__(self, key=None, model_name="", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        super().__init__(key, model_name, base_url, **kwargs)


class HuggingFaceChat(Base):
    _FACTORY_NAME = "HuggingFace"

    def __init__(self, key=None, model_name="", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        super().__init__(key, model_name.split("___")[0], base_url, **kwargs)


class ModelScopeChat(Base):
    _FACTORY_NAME = "ModelScope"

    def __init__(self, key=None, model_name="", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        super().__init__(key, model_name.split("___")[0], base_url, **kwargs)


class BaiChuanChat(Base):
    _FACTORY_NAME = "BaiChuan"

    def __init__(self, key, model_name="Baichuan3-Turbo", base_url="https://api.baichuan-ai.com/v1", **kwargs):
        if not base_url:
            base_url = "https://api.baichuan-ai.com/v1"
        super().__init__(key, model_name, base_url, **kwargs)

    @staticmethod
    def _format_params(params):
        return {
            "temperature": params.get("temperature", 0.3),
            "top_p": params.get("top_p", 0.85),
        }

    def _clean_conf(self, gen_conf):
        return {
            "temperature": gen_conf.get("temperature", 0.3),
            "top_p": gen_conf.get("top_p", 0.85),
        }

    def _chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        response = self.client.chat.completions.create(
            model=self.model_name,
            messages=history,
            extra_body={"tools": [{"type": "web_search", "web_search": {"enable": True, "search_mode": "performance_first"}}]},
            **gen_conf,
        )
        if not response.choices:
            raise ValueError("LLM returned empty response")
        ans = response.choices[0].message.content.strip()
        if response.choices[0].finish_reason == "length":
            if is_chinese([ans]):
                ans += LENGTH_NOTIFICATION_CN
            else:
                ans += LENGTH_NOTIFICATION_EN
        return ans, total_token_count_from_response(response)

    def chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> Iterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        if "max_tokens" in gen_conf:
            del gen_conf["max_tokens"]
        ans = ""
        total_tokens = 0
        try:
            response = self.client.chat.completions.create(
                model=self.model_name,
                messages=history,
                extra_body={"tools": [{"type": "web_search", "web_search": {"enable": True, "search_mode": "performance_first"}}]},
                stream=True,
                **self._format_params(gen_conf),
            )
            for resp in response:
                if not resp.choices:
                    continue
                if not resp.choices[0].delta.content:
                    resp.choices[0].delta.content = ""
                ans = resp.choices[0].delta.content
                tol = total_token_count_from_response(resp)
                if not tol:
                    total_tokens += num_tokens_from_string(resp.choices[0].delta.content)
                else:
                    total_tokens = tol
                if resp.choices[0].finish_reason == "length":
                    if is_chinese([ans]):
                        ans += LENGTH_NOTIFICATION_CN
                    else:
                        ans += LENGTH_NOTIFICATION_EN
                yield ans

        except Exception as e:
            yield ans + "\n**ERROR**: " + str(e)

        yield total_tokens


class LocalAIChat(Base):
    _FACTORY_NAME = "LocalAI"

    def __init__(self, key, model_name, base_url=None, **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        # 必须先规范化再 super()：Base.__init__ 会用传入的 base_url 建 async_client，
        # 探测与生产的流式路径都走 async_client，顺序反了就会漏掉 /v1
        base_url = ensure_api_version(base_url)
        super().__init__(key, model_name, base_url=base_url, **kwargs)
        self.client = OpenAI(api_key="empty", base_url=base_url)
        self.model_name = model_name.split("___")[0]


class LocalLLM(Base):
    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        # Jina clients belong to one invocation/loop. Retain the independent
        # Base OpenAI/tool facades without sharing Jina across event loops.
        super().__init__(key, model_name, base_url=base_url, **kwargs)

    def _prepare_prompt(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any]) -> Any:
        from core.svr.jina_server import Prompt

        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        return Prompt(message=history, gen_conf=gen_conf)

    def _create_client(self) -> Any:
        from jina import Client

        return Client(port=12345, protocol="grpc", asyncio=True)

    def _request_stream(self, client: Any, endpoint: str, prompt: Any) -> Any:
        from core.svr.jina_server import Generation

        return client.stream_doc(on=endpoint, inputs=prompt, return_type=Generation)

    async def _responses(self, endpoint: str, prompt: Any) -> AsyncGenerator[str, None]:
        client = self._create_client()
        try:
            res = self._request_stream(client, endpoint, prompt)
            try:
                async for response in res:
                    yield response.text
            finally:
                await res.aclose()
        finally:
            close = getattr(client, "aclose", None) or getattr(client, "close", None)
            if close is not None:
                result = close()
                if inspect.isawaitable(result):
                    await result

    def _stream_response(self, endpoint: str, prompt: Any) -> Iterator[str | int]:
        answer = ""
        try:
            with closing(iterate_owned_stream(lambda: self._responses(endpoint, prompt))) as responses:
                for answer in responses:
                    yield answer
        except Exception as error:
            yield answer + "\n**ERROR**: " + str(error)
        yield num_tokens_from_string(answer)

    def chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if "max_tokens" in gen_conf:
            del gen_conf["max_tokens"]
        prompt = self._prepare_prompt(system, history, gen_conf)
        answer = ""
        total_tokens = 0
        with closing(self._stream_response("/chat", prompt)) as responses:
            for response in responses:
                if isinstance(response, int):
                    total_tokens = response
                else:
                    answer = response
        return answer, total_tokens

    def chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> Iterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if "max_tokens" in gen_conf:
            del gen_conf["max_tokens"]
        prompt = self._prepare_prompt(system, history, gen_conf)
        return self._stream_response("/stream", prompt)


class VolcEngineChat(Base):
    _FACTORY_NAME = "VolcEngine"

    def __init__(self, key: str, model_name: str, base_url: str | None = "https://ark.cn-beijing.volces.com/api/v3", **kwargs: Any) -> None:
        base_url = base_url if base_url else "https://ark.cn-beijing.volces.com/api/v3"
        ark_api_key, model_name, _payload = decode_volc_key(key, model_name)
        super().__init__(ark_api_key, model_name, base_url, **kwargs)


class MistralChat(Base):
    _FACTORY_NAME = "Mistral"

    def __init__(self, key, model_name, base_url=None, **kwargs):
        super().__init__(key, model_name, base_url=base_url, **kwargs)

        from mistralai.client import MistralClient

        self.client = MistralClient(api_key=key)
        self.model_name = model_name

    def _clean_conf(self, gen_conf):
        for k in list(gen_conf.keys()):
            if k not in ["temperature", "top_p", "max_tokens"]:
                del gen_conf[k]
        return gen_conf

    def _chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        gen_conf = self._clean_conf(gen_conf)
        response = self.client.chat(model=self.model_name, messages=history, **gen_conf)
        if not response.choices:
            raise ValueError("LLM returned empty response")
        ans = response.choices[0].message.content
        if response.choices[0].finish_reason == "length":
            if is_chinese(ans):
                ans += LENGTH_NOTIFICATION_CN
            else:
                ans += LENGTH_NOTIFICATION_EN
        return ans, total_token_count_from_response(response)

    def chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> Iterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        gen_conf = self._clean_conf(gen_conf)
        ans = ""
        total_tokens = 0
        try:
            response = self.client.chat_stream(model=self.model_name, messages=history, **gen_conf, **kwargs)
            for resp in response:
                if not resp.choices or not resp.choices[0].delta.content:
                    continue
                ans = resp.choices[0].delta.content
                total_tokens += 1
                if resp.choices[0].finish_reason == "length":
                    if is_chinese(ans):
                        ans += LENGTH_NOTIFICATION_CN
                    else:
                        ans += LENGTH_NOTIFICATION_EN
                yield ans

        except openai.APIError as e:
            yield ans + "\n**ERROR**: " + str(e)

        yield total_tokens


class LmStudioChat(Base):
    _FACTORY_NAME = "LM-Studio"

    def __init__(self, key, model_name, base_url, **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        super().__init__(key, model_name, base_url, **kwargs)
        self.client = OpenAI(api_key="lm-studio", base_url=base_url)
        self.model_name = model_name


class OpenAI_APIChat(Base):
    _FACTORY_NAME = ["VLLM", "OpenAI-API-Compatible"]

    def __init__(self, key, model_name, base_url, **kwargs):
        if not base_url:
            raise ValueError("url cannot be None")
        model_name = model_name.split("___")[0]
        # 与同厂商的 embedding / vision / rerank 通道保持一致：同一个 base_url
        # 不该在四种模型类型上被解释成四个不同地址
        super().__init__(key, model_name, ensure_api_version(base_url), **kwargs)


class NewAPIChat(Base):
    _FACTORY_NAME = "New API"
    _use_openai_clients = False

    def __init__(self, key: str, model_name: str, base_url: str, **kwargs: Any) -> None:
        from core.llm import new_api

        super().__init__(key, new_api.wire_name(model_name), base_url, **kwargs)
        self.client = new_api.sync_client(key, base_url)
        self.async_client = new_api.async_client(key, base_url)


class Xiaomi(Base):
    _FACTORY_NAME = "Xiaomi"

    def __init__(self, key: str, model_name: str, base_url: str | None, **kwargs: Any) -> None:
        if not base_url:
            base_url = "https://api.xiaomimimo.com/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class LeptonAIChat(Base):
    _FACTORY_NAME = "LeptonAI"

    def __init__(self, key, model_name, base_url=None, **kwargs):
        if not base_url:
            base_url = append_path_segment("https://" + model_name + ".lepton.run", "api/v1")
        super().__init__(key, model_name, base_url, **kwargs)


class ReplicateChat(Base):
    _FACTORY_NAME = "Replicate"

    def __init__(self, key: str | dict[str, Any], model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        self.api_key = normalize_replicate_key(key)
        self.model_name = model_name
        self.base_url = base_url
        self.timeout = float(kwargs.get("timeout", os.environ.get("LLM_TIMEOUT_SECONDS", 600)))
        self.is_tools = False
        self.tools = []
        self.toolcall_sessions = {}
        self.max_rounds = kwargs.get("max_rounds", 5)

    def bind_tools(self, toolcall_session: Any = None, tools: list[Any] | None = None) -> None:
        raise ValueError("Replicate tool calling is unavailable")

    @staticmethod
    def _input(system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None) -> dict[str, Any]:
        options = deepcopy(gen_conf or {})
        options.pop("max_tokens", None)
        messages = deepcopy(history or [])
        if system and (not messages or messages[0].get("role") != "system"):
            messages.insert(0, {"role": "system", "content": system})
        system_prompt = messages[0]["content"] if messages and messages[0].get("role") == "system" else ""
        prompt = "\n".join(item["role"] + ":" + item["content"] for item in messages[-5:] if item.get("role") != "system")
        return {**options, "system_prompt": system_prompt, "prompt": prompt}

    async def async_chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        try:
            async with asyncio.timeout(self.timeout), replicate_session(self.api_key, self.base_url, self.timeout) as client:
                response = await client.async_run(self.model_name, input=self._input(system, history, gen_conf))
                if isinstance(response, str):
                    answer = response
                elif isinstance(response, list) and all(isinstance(part, str) for part in response):
                    answer = "".join(response)
                elif hasattr(response, "__aiter__"):
                    async with aclosing(response):
                        parts = [part async for part in response]
                    if any(not isinstance(part, str) for part in parts):
                        raise ValueError("Invalid Replicate chat output")
                    answer = "".join(parts)
                else:
                    raise ValueError("Invalid Replicate chat output")
            return answer, num_tokens_from_string(answer)
        except Exception:
            return "**ERROR**: Replicate chat request failed", 0

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> AsyncIterator[str | int]:
        answer = ""
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.timeout
            async with replicate_session(self.api_key, self.base_url, self.timeout) as client:
                async with asyncio.timeout_at(deadline):
                    response = await client.async_stream(self.model_name, input=self._input(system, history, gen_conf))
                async with aclosing(response) as stream:
                    while True:
                        if loop.time() >= deadline:
                            raise TimeoutError
                        # The sync bridge advances each item in a new task. Do
                        # not keep a task-bound timeout context across a yield.
                        async with asyncio.timeout_at(deadline):
                            try:
                                event = await anext(stream)
                            except StopAsyncIteration:
                                break
                        if loop.time() >= deadline:
                            raise TimeoutError
                        delta = str(event)
                        if delta:
                            answer += delta
                            yield delta
        except Exception:
            yield "**ERROR**: Replicate chat request failed"
        yield num_tokens_from_string(answer)

    def _chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        async def result() -> AsyncGenerator[tuple[str, int], None]:
            yield await self.async_chat(None, history, gen_conf, **kwargs)

        with closing(iterate_owned_stream(result)) as stream:
            return next(stream)

    def chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> Iterator[str | int]:
        with closing(iterate_owned_stream(lambda: self.async_chat_streamly(system, history, gen_conf, **kwargs))) as stream:
            yield from stream


class SparkChat(Base):
    _FACTORY_NAME = "XunFei Spark"

    def __init__(self, key, model_name, base_url="https://spark-api-open.xf-yun.com/v1", **kwargs):
        if not base_url:
            base_url = "https://spark-api-open.xf-yun.com/v1"
        model2version = {
            "Spark-Max": "generalv3.5",
            "Spark-Max-32K": "max-32k",
            "Spark-Lite": "lite",
            "Spark-Pro": "generalv3",
            "Spark-Pro-128K": "pro-128k",
            "Spark-4.0-Ultra": "4.0Ultra",
        }
        version2model = {v: k for k, v in model2version.items()}
        assert model_name in model2version or model_name in version2model, f"The given model name is not supported yet. Support: {list(model2version.keys())}"
        if model_name in model2version:
            model_version = model2version[model_name]
        else:
            model_version = model_name
        super().__init__(key, model_version, base_url, **kwargs)


class GoogleChat(Base):
    _FACTORY_NAME = "Google Cloud"

    # Never hand a service account envelope to the inherited OpenAI transport.
    _use_openai_clients = False

    @staticmethod
    def _vertex_http_options(region: str) -> Any:
        region_norm = (region or "").strip().lower()
        multipoint_hosts = {
            "eu": "https://aiplatform.eu.rep.googleapis.com/",
            "us": "https://aiplatform.us.rep.googleapis.com/",
        }
        base_url = multipoint_hosts.get(region_norm)
        if base_url:
            from google.genai.types import HttpOptions

            return HttpOptions(base_url=base_url, api_version="v1")
        return None

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url=base_url, **kwargs)
        project_id, region, credits = vertex_credentials(key)
        if "claude" in self.model_name:
            from anthropic import AnthropicVertex, AsyncAnthropicVertex
            from google.auth.transport.requests import Request

            options: dict[str, Any] = {"region": region, "project_id": project_id}
            if credits is not None:
                try:
                    credits.refresh(Request())
                except Exception as error:
                    raise vertex_request_error(error) from None
                options["access_token"] = credits.token
            self.client = AnthropicVertex(**options)
            self.async_client = AsyncAnthropicVertex(**options)
        else:
            from google import genai

            client_kwargs: dict[str, Any] = {"vertexai": True, "project": project_id, "location": region}
            http_options = self._vertex_http_options(region)
            if http_options is not None:
                # The SDK also puts location in the URL path.
                client_kwargs["location"] = region.strip().lower()
                client_kwargs["http_options"] = http_options
            if credits is not None:
                client_kwargs["credentials"] = credits
            self.client = genai.Client(**client_kwargs)
            # The bundle and connection probe close the two transports separately.
            self.async_client = self.client.aio

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        if "claude" in self.model_name:
            gen_conf.setdefault("max_tokens", 8192)
        else:
            if "max_tokens" in gen_conf:
                gen_conf["max_output_tokens"] = gen_conf["max_tokens"]
                del gen_conf["max_tokens"]
            for k in list(gen_conf.keys()):
                if k not in ["temperature", "top_p", "max_output_tokens", "thinking_budget"]:
                    del gen_conf[k]
        return gen_conf

    def _chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        system = history[0]["content"] if history and history[0]["role"] == "system" else ""

        if "claude" in self.model_name:
            gen_conf = self._clean_conf(gen_conf)
            try:
                response = self.client.messages.create(
                    model=self.model_name,
                    messages=[h for h in history if h["role"] != "system"],
                    system=system,
                    stream=False,
                    **gen_conf,
                ).to_dict()
            except Exception as error:
                raise vertex_request_error(error) from None
            ans = response["content"][0]["text"]
            if response["stop_reason"] == "max_tokens":
                ans += "...\nFor the content length reason, it stopped, continue?" if is_english([ans]) else "······\n由于长度的原因，回答被截断了，要继续吗？"
            return (
                ans,
                response["usage"]["input_tokens"] + response["usage"]["output_tokens"],
            )

        # Gemini models with google-genai SDK
        # Set default thinking_budget=0 if not specified
        if "thinking_budget" not in gen_conf:
            gen_conf["thinking_budget"] = 0

        thinking_budget = gen_conf.pop("thinking_budget", 0)
        gen_conf = self._clean_conf(gen_conf)

        # Build GenerateContentConfig
        try:
            from google.genai.types import Content, GenerateContentConfig, Part, ThinkingConfig
        except ImportError as e:
            logging.error(f"[GoogleChat] Failed to import google-genai: {e}. Please install: pip install google-genai>=1.41.0")
            raise

        config_dict = {}
        if system:
            config_dict["system_instruction"] = system
        if "temperature" in gen_conf:
            config_dict["temperature"] = gen_conf["temperature"]
        if "top_p" in gen_conf:
            config_dict["top_p"] = gen_conf["top_p"]
        if "max_output_tokens" in gen_conf:
            config_dict["max_output_tokens"] = gen_conf["max_output_tokens"]

        # Add ThinkingConfig
        config_dict["thinking_config"] = ThinkingConfig(thinking_budget=thinking_budget)

        config = GenerateContentConfig(**config_dict)

        # Convert history to google-genai Content format
        contents = []
        for item in history:
            if item["role"] == "system":
                continue
            # google-genai uses 'model' instead of 'assistant'
            role = "model" if item["role"] == "assistant" else item["role"]
            content = Content(
                role=role,
                parts=[Part(text=item["content"])],
            )
            contents.append(content)

        try:
            response = self.client.models.generate_content(model=self.model_name, contents=contents, config=config)
        except Exception as error:
            raise vertex_request_error(error) from None

        ans = response.text
        # Get token count from response
        try:
            total_tokens = response.usage_metadata.total_token_count
        except Exception:
            total_tokens = 0

        return ans, total_tokens

    def chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> Iterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if "claude" in self.model_name:
            gen_conf = self._clean_conf(gen_conf)
            ans = ""
            total_tokens = 0
            try:
                response = self.client.messages.create(
                    model=self.model_name,
                    messages=history,
                    system=system,
                    stream=True,
                    **gen_conf,
                )
                for res in response.iter_lines():
                    res = res.decode("utf-8")
                    if "content_block_delta" in res and "data" in res:
                        text = json.loads(res[6:])["delta"]["text"]
                        ans = text
                        total_tokens += num_tokens_from_string(text)
            except Exception as e:
                yield "\n**ERROR**: " + str(vertex_request_error(e))

            yield total_tokens
        else:
            # Gemini models with google-genai SDK
            ans = ""
            total_tokens = 0

            # Set default thinking_budget=0 if not specified
            if "thinking_budget" not in gen_conf:
                gen_conf["thinking_budget"] = 0

            thinking_budget = gen_conf.pop("thinking_budget", 0)
            gen_conf = self._clean_conf(gen_conf)

            # Build GenerateContentConfig
            try:
                from google.genai.types import Content, GenerateContentConfig, Part, ThinkingConfig
            except ImportError as e:
                logging.error(f"[GoogleChat] Failed to import google-genai: {e}. Please install: pip install google-genai>=1.41.0")
                raise

            config_dict = {}
            if system:
                config_dict["system_instruction"] = system
            if "temperature" in gen_conf:
                config_dict["temperature"] = gen_conf["temperature"]
            if "top_p" in gen_conf:
                config_dict["top_p"] = gen_conf["top_p"]
            if "max_output_tokens" in gen_conf:
                config_dict["max_output_tokens"] = gen_conf["max_output_tokens"]

            # Add ThinkingConfig
            config_dict["thinking_config"] = ThinkingConfig(thinking_budget=thinking_budget)

            config = GenerateContentConfig(**config_dict)

            # Convert history to google-genai Content format
            contents = []
            for item in history:
                # google-genai uses 'model' instead of 'assistant'
                role = "model" if item["role"] == "assistant" else item["role"]
                content = Content(
                    role=role,
                    parts=[Part(text=item["content"])],
                )
                contents.append(content)

            try:
                for chunk in self.client.models.generate_content_stream(
                    model=self.model_name,
                    contents=contents,
                    config=config,
                ):
                    text = chunk.text
                    if not text:
                        continue
                    ans = text
                    total_tokens += num_tokens_from_string(text)
                    yield ans

            except Exception as e:
                yield "\n**ERROR**: " + str(vertex_request_error(e))

            yield total_tokens

    async def _async_chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        system = history[0]["content"] if history and history[0]["role"] == "system" else ""
        history = [h for h in history if h["role"] != "system"]
        gen_conf = self._clean_conf(dict(gen_conf or {}))
        if "claude" in self.model_name:
            try:
                message = await self.async_client.messages.create(model=self.model_name, messages=history, system=system, stream=False, **gen_conf)
            except Exception as error:
                raise vertex_request_error(error) from None
            return "".join(block.text for block in message.content if block.type == "text"), message.usage.input_tokens + message.usage.output_tokens

        from google.genai.types import Content, GenerateContentConfig, Part, ThinkingConfig

        thinking_budget = gen_conf.pop("thinking_budget", 0)
        config = GenerateContentConfig(system_instruction=system or None, thinking_config=ThinkingConfig(thinking_budget=thinking_budget), **gen_conf)
        contents = [Content(role="model" if h["role"] == "assistant" else h["role"], parts=[Part(text=h["content"])]) for h in history]
        try:
            response = await self.client.aio.models.generate_content(model=self.model_name, contents=contents, config=config)
        except Exception as error:
            raise vertex_request_error(error) from None
        answer = response.text or ""
        usage = response.usage_metadata
        return answer, usage.total_token_count if usage and usage.total_token_count is not None else num_tokens_from_string(answer)

    async def _async_chat_streamly(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[tuple[str, int]]:
        system = history[0]["content"] if history and history[0]["role"] == "system" else ""
        history = [h for h in history if h["role"] != "system"]
        gen_conf = self._clean_conf(dict(gen_conf or {}))
        if "claude" in self.model_name:
            try:
                async with self.async_client.messages.stream(model=self.model_name, messages=history, system=system, **gen_conf) as stream:
                    async for text in stream.text_stream:
                        yield text, num_tokens_from_string(text)
            except Exception as error:
                raise vertex_request_error(error) from None
            return

        from google.genai.types import Content, GenerateContentConfig, Part, ThinkingConfig

        thinking_budget = gen_conf.pop("thinking_budget", 0)
        config = GenerateContentConfig(system_instruction=system or None, thinking_config=ThinkingConfig(thinking_budget=thinking_budget), **gen_conf)
        contents = [Content(role="model" if h["role"] == "assistant" else h["role"], parts=[Part(text=h["content"])]) for h in history]
        try:
            chunks = await self.client.aio.models.generate_content_stream(model=self.model_name, contents=contents, config=config)
            async with aclosing(chunks):
                async for chunk in chunks:
                    if text := chunk.text:
                        yield text, num_tokens_from_string(text)
        except Exception as error:
            raise vertex_request_error(error) from None


class TokenPonyChat(Base):
    _FACTORY_NAME = "TokenPony"

    def __init__(self, key, model_name, base_url="https://ragflow.vip-api.tokenpony.cn/v1", **kwargs):
        if not base_url:
            base_url = "https://ragflow.vip-api.tokenpony.cn/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class N1nChat(Base):
    _FACTORY_NAME = "n1n"

    def __init__(self, key, model_name, base_url="https://api.n1n.ai/v1", **kwargs):
        if not base_url:
            base_url = "https://api.n1n.ai/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class AvianChat(Base):
    _FACTORY_NAME = "Avian"

    def __init__(self, key, model_name, base_url="https://api.avian.io/v1", **kwargs):
        if not base_url:
            base_url = "https://api.avian.io/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class AstraflowChat(Base):
    _FACTORY_NAME = "Astraflow"

    def __init__(self, key, model_name, base_url="https://api-us-ca.umodelverse.ai/v1", **kwargs):
        if not base_url:
            base_url = "https://api-us-ca.umodelverse.ai/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class AstraflowCNChat(Base):
    _FACTORY_NAME = "Astraflow-CN"

    def __init__(self, key, model_name, base_url="https://api.modelverse.cn/v1", **kwargs):
        if not base_url:
            base_url = "https://api.modelverse.cn/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class FuturMixChat(Base):
    _FACTORY_NAME = "FuturMix"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url or "https://futurmix.ai/v1", **kwargs)


class LiteLLMBase(ToolHistoryMixin, ABC):
    _FACTORY_NAME = [
        "Tongyi-Qianwen",
        "Bedrock",
        "Moonshot",
        "xAI",
        "DeepInfra",
        "Groq",
        "Cohere",
        "Gemini",
        "DeepSeek",
        "NVIDIA",
        "TogetherAI",
        "Anthropic",
        "Ollama",
        "LongCat",
        "CometAPI",
        "SILICONFLOW",
        "OpenRouter",
        "StepFun",
        "PPIO",
        "PerfXCloud",
        "Upstage",
        "NovitaAI",
        "01.AI",
        "GiteeAI",
        "302.AI",
        "Jiekou.AI",
        "ZHIPU-AI",
        "MiniMax",
        "DeerAPI",
        "GPUStack",
        "OpenAI",
        "Azure-OpenAI",
        "BaiduYiyan",
        "Tencent Hunyuan",
    ]

    def __init__(self, key: str | dict[str, Any], model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        self.timeout = int(os.environ.get("LLM_TIMEOUT_SECONDS", 600))
        self.provider = kwargs.get("provider", "")
        self.prefix = LITELLM_PROVIDER_PREFIX.get(self.provider, "")
        self.model_name = f"{self.prefix}{model_name}"
        self.api_key = key
        self.base_url = (base_url or FACTORY_DEFAULT_BASE_URL.get(self.provider, "")).rstrip("/")
        if self.provider == SupportedLiteLLMProvider.Tongyi_Qianwen and not self.base_url.endswith("/api/v1"):
            # Compatible DashScope endpoints use the OpenAI wire protocol.
            self.prefix = "openai/"
            self.model_name = f"{self.prefix}{model_name}"
        if self.provider == SupportedLiteLLMProvider.Anthropic:
            # Anthropic 是原生 /v1/messages 协议，LiteLLM 会自己补这一段。用户沿 OpenAI
            # 习惯多填的 /v1 必须先摘掉，否则拼成 .../v1/v1/messages 而 404。
            self.base_url = strip_trailing_segment(self.base_url, "v1")
        # Configure retry parameters
        self.max_retries = kwargs.get("max_retries", int(os.environ.get("LLM_MAX_RETRIES", 5)))
        self.base_delay = kwargs.get("retry_interval", float(os.environ.get("LLM_BASE_DELAY", 2.0)))
        self.max_rounds = kwargs.get("max_rounds", 5)
        self.is_tools = False
        self.tools = []
        self.toolcall_sessions = {}

        # Factory specific fields
        if self.provider == SupportedLiteLLMProvider.OpenRouter:
            credential = decode_openrouter_key(key)
            self.api_key = credential["api_key"]
            self.provider_order = credential["provider_order"]
        elif self.provider == SupportedLiteLLMProvider.Azure_OpenAI:
            self.api_key = json.loads(key).get("api_key", "")
            self.api_version = json.loads(key).get("api_version", "2024-02-01")
        elif self.provider == SupportedLiteLLMProvider.MiniMax:
            self.api_key, self.group_id = decode_minimax_key(key)
            self.base_url = base_url or FACTORY_DEFAULT_BASE_URL[self.provider]

    def _get_delay(self):
        return self.base_delay * random.uniform(10, 150)

    def _classify_error(self, error):
        error_str = str(error).lower()

        keywords_mapping = [
            (["quota", "capacity", "credit", "billing", "balance", "欠费"], LLMErrorCode.ERROR_QUOTA),
            (["rate limit", "429", "tpm limit", "too many requests", "requests per minute"], LLMErrorCode.ERROR_RATE_LIMIT),
            (["auth", "key", "apikey", "401", "forbidden", "permission"], LLMErrorCode.ERROR_AUTHENTICATION),
            (["invalid", "bad request", "400", "format", "malformed", "parameter"], LLMErrorCode.ERROR_INVALID_REQUEST),
            (["server", "503", "502", "504", "500", "unavailable"], LLMErrorCode.ERROR_SERVER),
            (["timeout", "timed out"], LLMErrorCode.ERROR_TIMEOUT),
            (["connect", "network", "unreachable", "dns"], LLMErrorCode.ERROR_CONNECTION),
            (["filter", "content", "policy", "blocked", "safety", "inappropriate"], LLMErrorCode.ERROR_CONTENT_FILTER),
            (["model", "not found", "does not exist", "not available"], LLMErrorCode.ERROR_MODEL),
            (["max rounds"], LLMErrorCode.ERROR_MODEL),
        ]
        for words, code in keywords_mapping:
            if re.search("({})".format("|".join(words)), error_str):
                return code

        return LLMErrorCode.ERROR_GENERIC

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        gen_conf, _ = _apply_model_family_policies(
            self.model_name,
            backend="litellm",
            provider=self.provider,
            gen_conf=gen_conf,
        )

        gen_conf.pop("max_tokens", None)
        return {key: value for key, value in gen_conf.items() if key in LITELLM_ALLOWED_GEN_CONF_KEYS}

    def _need_reasoning_content_back(self) -> bool:
        return self.provider == SupportedLiteLLMProvider.DeepSeek

    @asynccontextmanager
    async def _completion(self, completion_args: dict[str, Any]) -> AsyncIterator[Any]:
        """Own the MiniMax SDK client through response/stream consumption.

        LiteLLM does not put extra_query on the URL: 1.82.5 and 1.111.1 both
        send it inside the JSON body (measured against a local upstream).
        A request hook adds encoded query values after SDK endpoint construction;
        SDK default_query would rename repeated keys and drop empty values.
        """
        if self.provider != SupportedLiteLLMProvider.MiniMax:
            completion_args = _move_litellm_provider_body_fields(self.provider, dict(completion_args))
            yield await litellm.acompletion(**completion_args, drop_params=True, timeout=self.timeout)
            return
        options = dict(completion_args)
        query = options.pop("extra_query", {})

        async def apply_query(request: httpx2.Request) -> None:
            request.url = request.url.copy_merge_params(query)

        http_client = httpx2.AsyncClient(event_hooks={"request": [apply_query]})
        async with AsyncOpenAI(api_key=self.api_key, base_url=options["api_base"], http_client=http_client, timeout=self.timeout, max_retries=self.max_retries) as client:
            yield await litellm.acompletion(**options, client=client, drop_params=True, timeout=self.timeout)

    async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        hist = list(history) if history else []
        if system:
            if not hist or hist[0].get("role") != "system":
                hist.insert(0, {"role": "system", "content": system})

        logging.info("[HISTORY]" + json.dumps(hist, ensure_ascii=False, indent=2))
        modern_openai_limit = self.provider in {SupportedLiteLLMProvider.OpenAI, SupportedLiteLLMProvider.Azure_OpenAI} and uses_modern_openai_parameters(self.model_name)
        if modern_openai_limit:
            gen_conf, kwargs = _apply_model_family_policies(self.model_name, backend="litellm", provider=self.provider, gen_conf=gen_conf, request_kwargs=kwargs)
        gen_conf = self._clean_conf(gen_conf)
        if "extra_body" in gen_conf and "extra_body" in kwargs:
            kwargs["extra_body"] = {**gen_conf["extra_body"], **kwargs["extra_body"]}

        completion_args = self._construct_completion_args(history=hist, stream=False, tools=False, **{**gen_conf, **kwargs})

        for attempt in range(self.max_retries + 1):
            try:
                async with self._completion(completion_args) as response:
                    tokens = chat_tokens_from_response(response) or total_token_count_from_response(response) or 0
                    if not response.choices or not response.choices[0].message or not response.choices[0].message.content:
                        return "", tokens
                    ans = response.choices[0].message.content.strip()
                    if response.choices[0].finish_reason == "length":
                        ans = self._length_stop(ans)

                    return ans, tokens
            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    return e, 0

        raise AssertionError("Shouldn't be here.")

    async def async_chat_streamly(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        logging.info("[HISTORY STREAMLY]" + json.dumps(history, ensure_ascii=False, indent=4))
        gen_conf = self._clean_conf(gen_conf)
        reasoning_start = False
        total_tokens = 0

        request_options = {key: kwargs[key] for key in ("extra_headers", "extra_query", "chat_template_kwargs") if key in kwargs}
        completion_args = self._construct_completion_args(history=history, stream=True, tools=False, **{**gen_conf, **request_options})
        stop = kwargs.get("stop")
        if stop:
            completion_args["stop"] = stop

        for attempt in range(self.max_retries + 1):
            try:
                async with self._completion(completion_args) as stream:
                    usage = _StreamUsage()
                    async for resp in stream:
                        usage.observe(resp)
                        if not hasattr(resp, "choices") or not resp.choices:
                            continue

                        delta = resp.choices[0].delta
                        if not hasattr(delta, "content") or delta.content is None:
                            delta.content = ""

                        _reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                        if kwargs.get("with_reasoning", True) and _reasoning:
                            ans = ""
                            if not reasoning_start:
                                reasoning_start = True
                                ans = "<think>"
                            ans += _reasoning + "</think>"
                        else:
                            reasoning_start = False
                            ans = delta.content

                        usage.count_content(resp, delta.content)

                        finish_reason = resp.choices[0].finish_reason if hasattr(resp.choices[0], "finish_reason") else ""
                        if finish_reason == "length":
                            if is_chinese(ans):
                                ans += LENGTH_NOTIFICATION_CN
                            else:
                                ans += LENGTH_NOTIFICATION_EN

                        yield ans
                        if kwargs.get("with_reasoning", True) and _reasoning and delta.content:
                            reasoning_start = False
                            yield delta.content
                yield usage.total()
                return
            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    yield e
                    yield total_tokens
                    return

    def _length_stop(self, ans):
        if is_chinese([ans]):
            return ans + LENGTH_NOTIFICATION_CN
        return ans + LENGTH_NOTIFICATION_EN

    @property
    def _retryable_errors(self) -> set[str]:
        return {
            LLMErrorCode.ERROR_RATE_LIMIT,
            LLMErrorCode.ERROR_SERVER,
        }

    def _should_retry(self, error_code: str) -> bool:
        return error_code in self._retryable_errors

    async def _exceptions_async(self, e, attempt):
        logging.exception("LiteLLMBase async completion")
        error_code = self._classify_error(e)
        # max_retries=0（如添加模型时的探测）本就没有重试，报 MAX_RETRIES_EXCEEDED 会盖掉
        # 真正的分类（AUTH_ERROR / INVALID_REQUEST …），把用户往错方向引
        if attempt == self.max_retries and self.max_retries > 0:
            error_code = LLMErrorCode.ERROR_MAX_RETRIES

        # 必须同时看「还有剩余次数」：max_retries=0（探测）时分类仍可能落在可重试集合里，
        # 只判分类会白睡一次 20~300s 的退避、并且一个 chunk 都不 yield（错误被整条吞掉）
        if self._should_retry(error_code) and attempt < self.max_retries:
            delay = self._get_delay()
            logging.warning(f"Error: {error_code}. Retrying in {delay:.2f} seconds... (Attempt {attempt + 1}/{self.max_retries})")
            await asyncio.sleep(delay)
            return None
        msg = f"{ERROR_PREFIX}: {error_code} - {e!s}"
        logging.error(f"async_chat_streamly giving up: {msg}")
        return msg

    def _verbose_tool_use(self, name: str, args: dict[str, Any], res: Any) -> str:
        return "<tool_call>" + json.dumps({"name": name, "args": args, "result": str(res) if isinstance(res, Exception) else res}, ensure_ascii=False, indent=2) + "</tool_call>"

    def bind_tools(self, toolcall_session: Any = None, tools: list[Any] | None = None) -> None:
        binding = resolve_tool_binding(toolcall_session, tools)
        if binding is None:
            return
        self.toolcall_session, self.tools = binding
        self.is_tools = bool(self.tools)

    async def async_chat_with_tools(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, *, chat_template_kwargs: dict[str, Any] | None = None) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        gen_conf = self._clean_conf(gen_conf)
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})

        ans = ""
        tk_count = ChatTokens(0)
        hist = deepcopy(history)
        for attempt in range(self.max_retries + 1):
            history = deepcopy(hist)
            try:
                for _ in range(self.max_rounds + 1):
                    logging.info(f"{self.tools=}")

                    completion_args = self._construct_completion_args(history=history, stream=False, tools=True, **{**gen_conf, "chat_template_kwargs": chat_template_kwargs})
                    async with self._completion(completion_args) as response:
                        tk_count = tk_count.plus(chat_tokens_from_response(response) or total_token_count_from_response(response) or 0)

                    if not hasattr(response, "choices") or not response.choices or not response.choices[0].message:
                        raise Exception(f"500 response structure error. Response: {response}")

                    message = response.choices[0].message
                    _reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) or ""

                    if not hasattr(message, "tool_calls") or not message.tool_calls:
                        content = message.content
                        if not content or not content.strip():
                            if not ans.strip():
                                return (
                                    f"{ERROR_PREFIX}: {LLMErrorCode.ERROR_MODEL} - Model returned an empty final answer without tool calls (finish_reason={response.choices[0].finish_reason}).",
                                    tk_count,
                                )
                            content = ""
                        if _reasoning:
                            ans += f"<think>{_reasoning}</think>"
                        ans += content
                        if response.choices[0].finish_reason == "length":
                            ans = self._length_stop(ans)
                        return ans, tk_count

                    async def _exec_tool(tc: Any) -> ToolResult:
                        name = tc.function.name
                        try:
                            args = _parse_tool_arguments(tc.function.name, tc.function.arguments)
                            if hasattr(self.toolcall_session, "tool_call_async"):
                                result = await self.toolcall_session.tool_call_async(name, args)
                            else:
                                result = await thread_pool_exec(self.toolcall_session.tool_call, name, args)
                            return tc, name, args, result, None
                        except Exception as e:
                            logging.exception(f"Tool call failed: {tc}")
                            return tc, name, {}, None, e

                    logging.info(f"Response tool_calls={message.tool_calls}")
                    results = await asyncio.gather(*[_exec_tool(tc) for tc in message.tool_calls])
                    history = self._append_history_batch(history, results, reasoning_content=_reasoning if self._need_reasoning_content_back() else None)
                    for tc, name, args, result, err in results:
                        ans += self._verbose_tool_use(name, args, tool_failure_text(err) if err else result)

                logging.warning(f"Exceed max rounds: {self.max_rounds}")
                history.append({"role": "user", "content": f"Exceed max rounds: {self.max_rounds}"})

                response, token_count = await self.async_chat("", history, gen_conf, chat_template_kwargs=chat_template_kwargs)
                ans += response
                tk_count = tk_count.plus(token_count)
                return ans, tk_count

            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    return e, tk_count

        raise AssertionError("Shouldn't be here.")

    async def async_chat_streamly_with_tools(
        self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, *, chat_template_kwargs: dict[str, Any] | None = None
    ) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        gen_conf = self._clean_conf(gen_conf)
        tools = self.tools
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})

        total_tokens = ChatTokens(0)
        hist = deepcopy(history)

        for attempt in range(self.max_retries + 1):
            history = deepcopy(hist)
            try:
                for _ in range(self.max_rounds + 1):
                    reasoning_start = False
                    reasoning_content = ""
                    logging.info(f"{tools=}")

                    completion_args = self._construct_completion_args(history=history, stream=True, tools=True, **{**gen_conf, "chat_template_kwargs": chat_template_kwargs})
                    async with self._completion(completion_args) as response:
                        final_tool_calls = {}
                        answer = ""

                        usage = _StreamUsage()
                        async for resp in response:
                            usage.observe(resp)
                            if not hasattr(resp, "choices") or not resp.choices:
                                continue

                            delta = resp.choices[0].delta
                            _reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None) or ""
                            if self._need_reasoning_content_back():
                                reasoning_content += _reasoning

                            if hasattr(delta, "tool_calls") and delta.tool_calls:
                                for tool_call in delta.tool_calls:
                                    index = tool_call.index
                                    if index not in final_tool_calls:
                                        if not tool_call.function.arguments:
                                            tool_call.function.arguments = ""
                                        final_tool_calls[index] = tool_call
                                    else:
                                        final_tool_calls[index].function.arguments += tool_call.function.arguments or ""

                            if not hasattr(delta, "content") or delta.content is None:
                                delta.content = ""

                            if getattr(delta, "tool_calls", None) and not delta.content and not _reasoning:
                                continue
                            if _reasoning:
                                ans = ""
                                if not reasoning_start:
                                    reasoning_start = True
                                    ans = "<think>"
                                ans += _reasoning + "</think>"
                                yield ans
                                if delta.content:
                                    reasoning_start = False
                                    answer += delta.content
                                    yield delta.content
                            else:
                                reasoning_start = False
                                answer += delta.content
                                yield delta.content

                            usage.count_content(resp, delta.content, tool_round=True)

                            finish_reason = getattr(resp.choices[0], "finish_reason", "")
                            if finish_reason == "length":
                                yield self._length_stop("")

                    total_tokens = total_tokens.plus(usage.total())
                    if answer and not final_tool_calls:
                        yield total_tokens
                        return

                    async def _exec_tool(tc: Any) -> ToolResult:
                        name = tc.function.name
                        try:
                            args = _parse_tool_arguments(tc.function.name, tc.function.arguments)
                            if hasattr(self.toolcall_session, "tool_call_async"):
                                result = await self.toolcall_session.tool_call_async(name, args)
                            else:
                                result = await thread_pool_exec(self.toolcall_session.tool_call, name, args)
                            return tc, name, args, result, None
                        except Exception as e:
                            logging.exception(f"Tool call failed: {tc}")
                            return tc, name, {}, None, e

                    tcs = list(final_tool_calls.values())
                    logging.info(f"[ToolLoop] executing {len(tcs)} tool(s): {[tc.function.name for tc in tcs]}")
                    for tc in tcs:
                        try:
                            args = _parse_tool_arguments(tc.function.name, tc.function.arguments)
                        except Exception:
                            args = {}
                        yield self._verbose_tool_use(tc.function.name, args, "Begin to call...")
                    results = await asyncio.gather(*[_exec_tool(tc) for tc in tcs])
                    history = self._append_history_batch(history, results, reasoning_content=reasoning_content if self._need_reasoning_content_back() else None)
                    for tc, name, args, result, err in results:
                        yield self._verbose_tool_use(name, args, tool_failure_text(err) if err else result)

                logging.warning(f"Exceed max rounds: {self.max_rounds}")
                history.append({"role": "user", "content": f"Exceed max rounds: {self.max_rounds}"})

                completion_args = self._construct_completion_args(history=history, stream=True, tools=True, **{**gen_conf, "chat_template_kwargs": chat_template_kwargs})
                response = await litellm.acompletion(
                    **completion_args,
                    drop_params=True,
                    timeout=self.timeout,
                )

                usage = _StreamUsage()
                async for resp in response:
                    usage.observe(resp)
                    if not hasattr(resp, "choices") or not resp.choices:
                        continue
                    delta = resp.choices[0].delta
                    if not hasattr(delta, "content") or delta.content is None:
                        continue
                    usage.count_content(resp, delta.content, tool_round=True)
                    yield delta.content

                yield total_tokens.plus(usage.total())
                return

            except Exception as e:
                e = await self._exceptions_async(e, attempt)
                if e:
                    yield e
                    yield total_tokens
                    return

        raise AssertionError("Shouldn't be here.")

    def _construct_completion_args(self, history: list[dict[str, Any]], stream: bool, tools: bool, **kwargs: Any) -> dict[str, Any]:
        if self.provider in {SupportedLiteLLMProvider.Anthropic, SupportedLiteLLMProvider.Bedrock}:
            apply_claude_sampling_policy(self.model_name.lower(), kwargs)
        completion_args = {
            "model": self.model_name,
            "messages": history,
            "api_key": self.api_key,
            "num_retries": self.max_retries,
            **kwargs,
        }
        # An explicit value, including an empty string, wins over the
        # per-turn identifier and can opt out of forwarding it.
        if "user" not in completion_args and (request_user := current_llm_user()):
            completion_args["user"] = request_user
        if stream:
            completion_args.update(
                {
                    "stream": stream,
                    "stream_options": {"include_usage": True},
                }
            )
        if tools and self.tools:
            completion_args.update(
                {
                    "tools": self.tools,
                    "tool_choice": "auto",
                }
            )
        if self.provider in FACTORY_DEFAULT_BASE_URL:
            completion_args.update({"api_base": self.base_url})
        elif self.provider == SupportedLiteLLMProvider.Bedrock:
            import boto3

            completion_args.pop("api_key", None)
            completion_args.pop("api_base", None)

            bedrock_key = json.loads(self.api_key)
            mode = bedrock_key.get("auth_mode")
            if not mode:
                logging.error("Bedrock auth_mode is not provided in the key")
                raise ValueError("Bedrock auth_mode must be provided in the key")

            bedrock_region = bedrock_key.get("bedrock_region")

            if mode == "access_key_secret":
                completion_args.update({"aws_region_name": bedrock_region})
                completion_args.update({"aws_access_key_id": bedrock_key.get("bedrock_ak")})
                completion_args.update({"aws_secret_access_key": bedrock_key.get("bedrock_sk")})
            elif mode == "iam_role":
                aws_role_arn = bedrock_key.get("aws_role_arn")
                sts_client = boto3.client("sts", region_name=bedrock_region)
                resp = sts_client.assume_role(RoleArn=aws_role_arn, RoleSessionName="BedrockSession")
                creds = resp["Credentials"]
                completion_args.update({"aws_region_name": bedrock_region})
                completion_args.update({"aws_access_key_id": creds["AccessKeyId"]})
                completion_args.update({"aws_secret_access_key": creds["SecretAccessKey"]})
                completion_args.update({"aws_session_token": creds["SessionToken"]})
            else:  # assume_role - use default credential chain (IRSA, instance profile, etc.)
                completion_args.update({"aws_region_name": bedrock_region})

        elif self.provider == SupportedLiteLLMProvider.OpenRouter:
            if self.provider_order:

                def _to_order_list(x):
                    if x is None:
                        return []
                    if isinstance(x, str):
                        return [s.strip() for s in x.split(",") if s.strip()]
                    if isinstance(x, (list, tuple)):
                        return [str(s).strip() for s in x if str(s).strip()]
                    return []

                extra_body = dict(completion_args.get("extra_body") or {})
                provider_cfg = {}
                provider_order = _to_order_list(self.provider_order)
                provider_cfg["order"] = provider_order
                provider_cfg["allow_fallbacks"] = False
                extra_body["provider"] = provider_cfg
                completion_args.update({"extra_body": extra_body})
        elif self.provider == SupportedLiteLLMProvider.GPUStack:
            completion_args.update(
                {
                    "api_base": ensure_api_version(self.base_url),
                }
            )
        elif self.provider == SupportedLiteLLMProvider.Azure_OpenAI:
            completion_args.pop("api_key", None)
            completion_args.pop("api_base", None)
            completion_args.update(
                {
                    "api_key": self.api_key,
                    "api_base": self.base_url,
                    "api_version": self.api_version,
                }
            )

        if self.provider == SupportedLiteLLMProvider.SILICONFLOW:
            # The OpenAI-compatible endpoint expects a boolean, not a thinking object.
            body = dict(completion_args.get("extra_body") or {})
            thinking = completion_args.pop("thinking", None)
            if isinstance(thinking, dict) and thinking.get("type") in ("enabled", "disabled"):
                thinking = thinking["type"] == "enabled"
            if thinking is not None:
                body.setdefault("enable_thinking", thinking)
            if "qwen3" in self.model_name.lower():
                body.setdefault("enable_thinking", False)
            if "enable_thinking" in body and not isinstance(body["enable_thinking"], bool):
                raise ValueError("SiliconFlow enable_thinking must be a boolean.")
            if body:
                completion_args["extra_body"] = body

        # Ollama deployments commonly sit behind a reverse proxy that enforces
        # Bearer auth. Ensure the Authorization header is set when an API key
        # is provided, while respecting any user-supplied headers. #11350
        extra_headers = deepcopy(completion_args.get("extra_headers") or {})
        if self.provider == SupportedLiteLLMProvider.Ollama and self.api_key and "Authorization" not in extra_headers:
            extra_headers["Authorization"] = f"Bearer {self.api_key}"
        if self.provider == SupportedLiteLLMProvider.MiniMax:
            api_base, query = minimax_request_options(self.base_url, self.group_id, completion_args.get("extra_query"))
            completion_args["api_base"] = api_base
            if query:
                completion_args["extra_query"] = query
        if extra_headers:
            completion_args["extra_headers"] = extra_headers
        return _chat_template_request_options(completion_args)


class RAGconChat(Base):
    """
    RAGcon Chat Provider - routes through LiteLLM proxy

    All model types are handled through a unified LiteLLM endpoint.
    Default Base URL: https://connect.ragcon.com/v1
    """

    _FACTORY_NAME = "RAGcon"

    def __init__(self, key, model_name, base_url=None, **kwargs):
        if not base_url:
            base_url = "https://connect.ragcon.com/v1"

        super().__init__(key, model_name, base_url, **kwargs)
