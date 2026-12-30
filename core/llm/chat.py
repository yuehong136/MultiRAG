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
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing, asynccontextmanager, closing
from copy import deepcopy
from datetime import date
from enum import StrEnum
from functools import partial
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx2
import litellm
import openai
from openai import AsyncAzureOpenAI, AsyncOpenAI, OpenAI
from openai.resources import AsyncChat

from common import model_http
from common.aimlapi_utils import model_client_options
from common.exceptions import TaskCanceledException, ToolError, UnknownToolOutcome, tool_failure_text
from common.llm_request_context import current_llm_user
from common.misc_utils import thread_pool_exec
from common.token_utils import ChatStreamFailure, ChatTokens, chat_tokens_from_response, num_tokens_from_string, total_token_count_from_response
from common.url_utils import append_path_segment, ensure_api_version, strip_trailing_segment
from common.volc_auth import decode_volc_key
from core.llm import FACTORY_DEFAULT_BASE_URL, LITELLM_PROVIDER_PREFIX, SupportedLiteLLMProvider, aimlapi_endpoint, greenpt_endpoint
from core.llm.async_stream import iterate_owned_stream
from core.llm.azure_auth import resolve_azure_credentials
from core.llm.chat_model.minimax_auth import decode_minimax_key, minimax_request_options
from core.llm.chat_model.minimax_content import MiniMaxContent, clean_minimax_content
from core.llm.chat_model.minimax_response import MiniMaxClient, MiniMaxError
from core.llm.chat_model.tool_history import ToolHistoryMixin, ToolResult
from core.llm.gemini import gemini_base, google_history, output_token_limit, with_system_instruction
from core.llm.model_policies import apply_claude_sampling_policy, chat_template_request_options, qwen3_requires_thinking, uses_modern_openai_parameters, without_tool_options
from core.llm.openrouter_auth import decode_openrouter_key
from core.llm.replicate_auth import normalize_replicate_key, replicate_session
from core.llm.tool_decorator import resolve_tool_binding
from core.llm.tool_turns import SavedChoice, TurnRecorder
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


def thinking_type_from_config(gen_conf: dict[str, Any]) -> str | None:
    value = gen_conf.get("thinking")
    if isinstance(value, dict):
        value = value.get("type")
    if value in ("enabled", "disabled"):
        return str(value)
    enabled = gen_conf.get("enable_thinking")
    if isinstance(enabled, bool):
        return "enabled" if enabled else "disabled"
    return None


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

    def _pop_thinking_controls() -> None:
        sanitized_gen_conf.pop("thinking", None)
        sanitized_gen_conf.pop("enable_thinking", None)

    # Canvas mode strings can include future selectors. Only send controls
    # supported by the driver, preserving native structured options.
    mode = sanitized_gen_conf.get("thinking")
    if isinstance(mode, str) and mode not in ("enabled", "disabled"):
        sanitized_gen_conf.pop("thinking")
    thinking_type = thinking_type_from_config(sanitized_gen_conf)
    if "qwen3" in model_name_lower and provider != SupportedLiteLLMProvider.SILICONFLOW:
        _pop_thinking_controls()
        enabled = qwen3_requires_thinking(model_name) or thinking_type == "enabled"
        if backend == "litellm" and provider in {SupportedLiteLLMProvider.Tongyi_Qianwen, SupportedLiteLLMProvider.Dashscope}:
            sanitized_gen_conf["enable_thinking"] = enabled
        else:
            target = sanitized_gen_conf if backend == "litellm" else sanitized_kwargs
            body = sanitized_gen_conf.pop("extra_body", None) or {}
            if backend == "base":
                body = {**body, **(sanitized_kwargs.get("extra_body") or {})}
            options = {"extra_body": body}
            if thinking_type:
                options["chat_template_kwargs"] = {"enable_thinking": enabled}
            target.update(chat_template_request_options(model_name, options))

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


_INTERRUPTED_TOOL_FINISH = frozenset({"length", "content_filter"})


def _unique_fields(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("Repeated field")
    return result


def _parse_tool_arguments(name: str, raw: str) -> dict[str, Any]:
    # A partially received argument is not permission to guess the rest and
    # perform an external action. Neither is an object that gives two values
    # for one field. Fail the entire batch on ambiguous or malformed JSON.
    try:
        arguments = json.loads(raw, object_pairs_hook=_unique_fields)
        json.dumps(arguments, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("Incomplete or invalid tool arguments") from None
    if not isinstance(arguments, dict):
        raise ToolError(f"Tool arguments for {name} must be a JSON object, got {type(arguments).__name__}", code="invalid_arguments")
    return arguments


def _response_tokens(response: Any) -> int:
    snapshot = chat_tokens_from_response(response)
    return snapshot if snapshot.calls else total_token_count_from_response(response) or 0


class _StreamUsage:
    """Providers may send cumulative usage repeatedly, or only on the last chunk."""

    def __init__(self) -> None:
        self.snapshot = ChatTokens(0)
        self.estimate = 0

    def observe(self, chunk: Any) -> None:
        snapshot = chat_tokens_from_response(chunk)
        if snapshot.calls:
            self.snapshot = snapshot

    def count_content(self, chunk: Any, content: str, *, tool_round: bool = False) -> None:
        if not self.snapshot.calls:
            count = total_token_count_from_response(chunk)
            if tool_round and count:
                self.estimate = count
            else:
                self.estimate += count or num_tokens_from_string(content)

    def total(self, error: Exception | None = None) -> ChatTokens:
        if isinstance(error, MiniMaxError) and error.tokens is not None:
            return error.tokens
        return self.snapshot if self.snapshot.calls else ChatTokens(self.estimate)


class _StreamedCalls:
    """Reassemble indexed deltas without allowing a completed tool identity to change."""

    def __init__(self, tools: list[dict[str, Any]]) -> None:
        self._names = {tool["function"]["name"] for tool in tools}
        self._slots: dict[int, Any] = {}
        self._choice: int | None = None
        self._conflict = False
        self._invalid_index = False

    def __bool__(self) -> bool:
        return bool(self._slots) or self._conflict or self._invalid_index

    def add(self, choice: int, fragment: Any) -> None:
        if self._choice is None:
            self._choice = choice
        index = getattr(fragment, "index", None)
        if type(index) is not int or index < 0:
            # Defer protocol errors until batch validation, outside the SDK retry loop.
            self._invalid_index = True
            return
        if choice != self._choice or getattr(fragment, "type", None) not in (None, "", "function"):
            self._conflict = True
            return
        if index not in self._slots:
            # Keep the SDK's own object. History and callbacks read it.
            if fragment.function is not None:
                fragment.function.arguments = fragment.function.arguments or ""
            self._slots[index] = fragment
            return
        call = self._slots[index]
        name = (call.function.name or "") if call.function is not None else ""
        # IDs are opaque. Only join distinct parts while the function itself
        # is still a prefix of a bound name; otherwise a change is ambiguous.
        partial = name not in self._names and any(bound.startswith(name) for bound in self._names)
        if fragment.id and fragment.id != call.id:
            if call.id and not partial:
                self._conflict = True
            call.id = (call.id or "") + fragment.id
        call.type = getattr(call, "type", None) or getattr(fragment, "type", None)
        if fragment.function is None:
            return
        if call.function is None:
            call.function = fragment.function
            call.function.arguments = fragment.function.arguments or ""
            return
        part = fragment.function.name or ""
        if part and (part != name or name not in self._names):
            merged = name + part
            if not partial or not any(bound.startswith(merged) for bound in self._names):
                self._conflict = True
            call.function.name = merged
        call.function.arguments += fragment.function.arguments or ""

    def batch(self) -> list[Any]:
        if self._invalid_index or self._slots.keys() != set(range(len(self._slots))):
            raise ValueError("Missing or invalid streamed tool index")
        if self._conflict:
            raise ValueError("Conflicting tool call fragments")
        ordered = [self._slots[index] for index in range(len(self._slots))]
        if any(call.function is None or call.function.name not in self._names for call in ordered):
            raise ValueError("Incomplete or unbound streamed tool name")
        return ordered


class _ToolRun:
    """One generation owns its continuation, retry budget and dispatched calls."""

    def __init__(self, system: str, history: list[dict[str, Any]]) -> None:
        self.history = deepcopy(history)
        if system and self.history and self.history[0].get("role") != "system":
            self.history.insert(0, {"role": "system", "content": system})
        self.retries = 0
        self.dispatched: set[str] = set()
        self.uncertain: set[tuple[str, str]] = set()

    def finish(self, max_rounds: int) -> None:
        logging.warning("Exceed max rounds: %d", max_rounds)
        self.history.append({"role": "user", "content": f"Exceed max rounds: {max_rounds}"})

    def prepare(self, calls: list[Any], *, interrupted: bool) -> list[ToolResult]:
        """Start every call of the batch or none of them."""
        if interrupted:
            raise ValueError("Tool request was cut short or filtered")
        batch: list[ToolResult] = []
        for call in calls:
            if not call.id or call.id in self.dispatched:
                raise ValueError("Missing or repeated tool call ID")
            self.dispatched.add(call.id)
            name = call.function.name
            try:
                args = _parse_tool_arguments(name, call.function.arguments)
            except ToolError as error:
                batch.append((call, name, {}, None, error))
                continue
            if self.uncertain and (name, json.dumps(args, sort_keys=True)) in self.uncertain:
                raise ValueError("Previous tool outcome is unknown")
            batch.append((call, name, args, None, None))
        if any(error for *_, error in batch):
            # The model may correct one call by changing its siblings as well.
            held = ToolError("Not executed: another tool call in this batch was invalid. Correct it and send the whole batch again.", code="batch_rejected")
            batch = [(call, name, args, None, error or held) for call, name, args, _, error in batch]
        return batch

    async def execute(self, session: Any, batch: list[ToolResult], record: Callable[[int, Callable[[], Awaitable[Any]]], Awaitable[Any]] | None = None) -> list[ToolResult]:
        async def start(name: str, args: dict[str, Any]) -> Any:
            if hasattr(session, "tool_call_async"):
                return await session.tool_call_async(name, args)
            return await thread_pool_exec(session.tool_call, name, args)

        async def invoke(slot: int, item: ToolResult) -> ToolResult:
            call, name, args, _, error = item
            if error is not None:
                return item
            # Some tools mutate arguments. Remember the request as dispatched.
            signature = (name, json.dumps(args, sort_keys=True))
            try:
                result = await (record(slot, partial(start, name, args)) if record else start(name, args))
                if isinstance(result, UnknownToolOutcome):
                    self.uncertain.add(signature)
                return call, name, args, result, None
            except TaskCanceledException:
                raise
            except Exception as exc:
                # ToolError is an explicit, model-readable rejection. Other
                # failures may occur after the operation actually took effect.
                if not isinstance(exc, ToolError):
                    self.uncertain.add(signature)
                logging.error("[Tool loop] Tool invocation failed.")
                return call, name, {}, None, exc

        if any(error for *_, error in batch):
            logging.info("[Tool loop] Rejected the batch before execution.")
        else:
            logging.info("[Tool loop] Processing %d tool call%s.", len(batch), "" if len(batch) == 1 else "s")
        tasks = [asyncio.create_task(invoke(slot, item)) for slot, item in enumerate(batch)]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            # Preserve the original pause/cancel signal (no ExceptionGroup)
            # and drain the other tasks before handing control back.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


class _AsyncToolChat(ToolHistoryMixin, ABC):
    """Retry one model request with the same transcript, outside tool execution."""

    max_retries: int
    max_rounds: int
    base_delay: float

    def _minimax_content(self) -> MiniMaxContent | None:
        return None

    @abstractmethod
    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]: ...

    @abstractmethod
    async def _async_chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]: ...

    @abstractmethod
    def _tool_response(
        self, history: list[dict[str, Any]], conf: dict[str, Any], *, stream: bool, allow_tools: bool, chat_template_kwargs: dict[str, Any] | None
    ) -> AbstractAsyncContextManager[Any]: ...

    def _get_delay(self) -> float:
        return self.base_delay * random.uniform(10, 150)

    def _classify_error(self, error: Exception) -> str:
        status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
        if status in (500, 502, 503, 504):
            return LLMErrorCode.ERROR_SERVER
        if status in (400, 401, 403):
            return LLMErrorCode.ERROR_INVALID_REQUEST if status == 400 else LLMErrorCode.ERROR_AUTHENTICATION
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

    def _length_stop(self, ans: str) -> str:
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

    def _terminal_error(self, e: Exception, error_code: str | None = None) -> str:
        if isinstance(e, TaskCanceledException):
            raise e
        code = error_code or self._classify_error(e)
        logging.error("Model request failed code=%s", code)
        return f"{ERROR_PREFIX}: {code} - {e!s}"

    async def _exceptions_async(self, e: Exception, attempt: int) -> str | None:
        if isinstance(e, TaskCanceledException):
            raise e
        error_code = self._classify_error(e)
        # max_retries=0（如添加模型时的探测）本就没有重试，报 MAX_RETRIES_EXCEEDED 会盖掉
        # 真正的分类（AUTH_ERROR / INVALID_REQUEST …），把用户往错方向引
        if self._should_retry(error_code) and attempt == self.max_retries and self.max_retries > 0:
            error_code = LLMErrorCode.ERROR_MAX_RETRIES

        # 必须同时看「还有剩余次数」：max_retries=0（探测）时分类仍可能落在可重试集合里，
        # 只判分类会白睡一次 20~300s 的退避、并且一个 chunk 都不 yield（错误被整条吞掉）
        if self._should_retry(error_code) and attempt < self.max_retries:
            delay = self._get_delay()
            logging.warning(f"Error: {error_code}. Retrying in {delay:.2f} seconds... (Attempt {attempt + 1}/{self.max_retries})")
            await asyncio.sleep(delay)
            return None

        return self._terminal_error(e, error_code)

    def _verbose_tool_use(self, name: str, args: dict[str, Any], res: Any) -> str:
        # LLMBundle removes this envelope for non-verbose consumers. JSON
        # values must never be able to end the envelope or open a thought.
        payload = json.dumps({"name": name, "args": args, "result": str(res) if isinstance(res, Exception) else res}, ensure_ascii=False, indent=2)
        return "<tool_call>" + payload.replace("<", r"\u003c") + "</tool_call>"

    def bind_tools(self, toolcall_session: Any = None, tools: list[Any] | None = None) -> None:
        binding = resolve_tool_binding(toolcall_session, tools)
        if binding is None:
            return
        self.toolcall_session, self.tools = binding
        self.is_tools = bool(self.tools)

    async def async_chat_with_tools(
        self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, *, chat_template_kwargs: dict[str, Any] | None = None, turns: TurnRecorder | None = None
    ) -> tuple[str, int]:
        conf = self._clean_conf(deepcopy(gen_conf or {}))
        run = _ToolRun(system, history)
        if turns is not None:
            run.history = await turns.opening(run.history)
        ans = ""
        tokens = ChatTokens(0)
        for turn in range(self.max_rounds + 2):
            summary = turn > self.max_rounds
            if summary:
                run.finish(self.max_rounds)
                conf = without_tool_options(conf)
                if chat_template_kwargs is not None:
                    chat_template_kwargs = without_tool_options(chat_template_kwargs)
            while True:
                if turns is not None and (choice := await turns.saved(turn)) is not None:
                    break
                try:
                    if summary:
                        response, count = await self._async_chat(run.history, conf, chat_template_kwargs=chat_template_kwargs)
                        if turns is not None:
                            await turns.keep(turn, SavedChoice.of(response), [])
                        return ans + response, tokens.plus(count)
                    logging.info("[Tool loop] Checking whether step %d needs tools.", turn + 1)
                    async with self._tool_response(run.history, conf, stream=False, allow_tools=True, chat_template_kwargs=chat_template_kwargs) as response:
                        tokens = tokens.plus(_response_tokens(response))
                        if not getattr(response, "choices", None) or not response.choices[0].message:
                            raise ValueError("500 response structure error.")
                        choice = response.choices[0]
                    break
                except Exception as error:
                    failure = await self._exceptions_async(error, run.retries)
                    if failure:
                        return failure, tokens
                    run.retries += 1

            message = choice.message
            reasoning = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) or ""
            calls = getattr(message, "tool_calls", None)
            if not calls:
                logging.info("[Tool loop] No tools requested at step %d.", turn + 1)
                content = message.content or ""
                if turns is not None:
                    await turns.keep(turn, SavedChoice.of(content, reasoning, finish_reason=choice.finish_reason), [])
                if not content.strip():
                    if not ans.strip():
                        return f"{ERROR_PREFIX}: {LLMErrorCode.ERROR_MODEL} - Model returned an empty final answer without tool calls (finish_reason={choice.finish_reason}).", tokens
                    content = ""
                if reasoning:
                    ans += f"<think>{reasoning}</think>"
                ans += content
                return self._length_stop(ans) if choice.finish_reason == "length" else ans, tokens

            # A failed tool, callback or history conversion can already have
            # external effects. Keep the entire batch outside model retry.
            try:
                batch = run.prepare(calls, interrupted=getattr(choice, "finish_reason", None) in _INTERRUPTED_TOOL_FINISH)
                if turns is not None:
                    batch = await turns.keep(turn, SavedChoice.of(message.content or "", reasoning, calls), batch)
                results = await run.execute(self.toolcall_session, batch, partial(turns.call, turn) if turns is not None else None)
                self._append_history_batch(run.history, results, reasoning_content=reasoning if self._need_reasoning_content_back() else None)
                for _, name, args, result, err in results:
                    ans += self._verbose_tool_use(name, args, tool_failure_text(err) if err else result)
            except Exception as error:
                return self._terminal_error(error), tokens
        raise AssertionError("Unreachable after the last model request")

    async def async_chat_streamly_with_tools(
        self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, *, chat_template_kwargs: dict[str, Any] | None = None, turns: TurnRecorder | None = None
    ) -> AsyncIterator[str | int]:
        conf = self._clean_conf(deepcopy(gen_conf or {}))
        run = _ToolRun(system, history)
        if turns is not None:
            run.history = await turns.opening(run.history)
        tokens = ChatTokens(0)
        for turn in range(self.max_rounds + 2):
            summary = turn > self.max_rounds
            if summary:
                run.finish(self.max_rounds)
                conf = without_tool_options(conf)
                if chat_template_kwargs is not None:
                    chat_template_kwargs = without_tool_options(chat_template_kwargs)
            while True:
                # Only the unfinished model response is discarded on retry.
                # Never re-emit even a reasoning fragment already handed out.
                calls = _StreamedCalls(self.tools)
                reasoning = text = ""
                interrupted = False
                emitted = answered = False
                usage = _StreamUsage()
                if turns is not None and (saved := await turns.saved(turn)) is not None:
                    text, reasoning = saved.message.content, saved.message.reasoning_content
                    answered = bool(text.strip())
                    if text:
                        yield text
                    for slot, call in enumerate(saved.message.tool_calls):
                        call.index = slot if call.index is None else call.index
                        calls.add(0, call)
                    break
                try:
                    if not summary:
                        logging.info("[Tool loop] Checking whether step %d needs tools.", turn + 1)
                    cleaner = self._minimax_content()
                    async with self._tool_response(run.history, conf, stream=True, allow_tools=not summary, chat_template_kwargs=chat_template_kwargs) as response:
                        async for chunk in response:
                            usage.observe(chunk)
                            if not getattr(chunk, "choices", None):
                                continue
                            choice = chunk.choices[0]
                            finish_reason = getattr(choice, "finish_reason", None)
                            interrupted |= finish_reason in _INTERRUPTED_TOOL_FINISH
                            delta = choice.delta
                            content = getattr(delta, "content", None) or ""
                            thought = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None) or ""
                            tool_calls = None if summary else getattr(delta, "tool_calls", None)
                            for call in tool_calls or ():
                                calls.add(getattr(choice, "index", 0), call)
                            if content or thought:
                                usage.count_content(chunk, content, tool_round=True)
                            if cleaner is not None:
                                content = cleaner.feed(content)
                                if finish_reason:
                                    content += cleaner.flush()
                            if thought and not summary:
                                if self._need_reasoning_content_back():
                                    reasoning += thought
                                emitted = True
                                yield f"<think>{thought}</think>"
                            if content:
                                emitted = True
                                answered |= bool(content.strip())
                                text += content
                                yield content
                            if finish_reason == "length" and not calls:
                                emitted = True
                                yield self._length_stop("")
                    if cleaner is not None and (tail := cleaner.flush()):
                        emitted = True
                        answered |= bool(tail.strip())
                        text += tail
                        yield tail
                    tokens = tokens.plus(usage.total())
                    break
                except Exception as error:
                    tokens = tokens.plus(usage.total(error))
                    # LiteLLM reports a stream without a finish frame as a
                    # retryable 503, even after a non-resumable tool delta.
                    if interrupted or getattr(error, "emitted_disqualifying_content", False):
                        failure = self._terminal_error(ValueError("Interrupted tool response"))
                    else:
                        failure = self._terminal_error(error) if emitted else await self._exceptions_async(error, run.retries)
                    if failure:
                        yield ChatStreamFailure(failure, tokens)
                        yield tokens
                        return
                    run.retries += 1

            if summary or not calls:
                if not summary:
                    logging.info("[Tool loop] No tools requested at step %d.", turn + 1)
                if turns is not None:
                    await turns.keep(turn, SavedChoice.of(text, reasoning), [])
                # A reasoning-only first turn may use the component's answer
                # fallback. After a tool, that fallback would omit its result.
                if turn and not answered:
                    yield ChatStreamFailure(f"{ERROR_PREFIX}: {LLMErrorCode.ERROR_MODEL} - Model returned an empty final answer after tool use.", tokens)
                yield tokens
                return
            try:
                ordered = calls.batch()
                batch = run.prepare(ordered, interrupted=interrupted)
                if turns is not None:
                    batch = await turns.keep(turn, SavedChoice.of(text, reasoning, ordered), batch)
                for _, name, _, _, error in batch:
                    if error is None:
                        yield self._verbose_tool_use(name, {}, "Running tool...")
                results = await run.execute(self.toolcall_session, batch, partial(turns.call, turn) if turns is not None else None)
                self._append_history_batch(run.history, results, reasoning_content=reasoning if self._need_reasoning_content_back() else None)
                for _, name, args, result, err in results:
                    yield self._verbose_tool_use(name, args, tool_failure_text(err) if err else result)
            except Exception as error:
                yield ChatStreamFailure(self._terminal_error(error), tokens)
                yield tokens
                return


@runtime_checkable
class _ToolChatClient(Protocol):
    @property
    def chat(self) -> AsyncChat: ...


class Base(_AsyncToolChat):
    _use_openai_clients = True
    _request_stream_usage = False
    _require_finish_reason = False
    _thinking_field = ""
    _thinking_alias = False

    def _outbound_history(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return history

    def _normalize_part(self, part: Any) -> None:
        if self._thinking_alias and isinstance(thought := getattr(part, "thinking", None), str) and not (getattr(part, "reasoning_content", None) or getattr(part, "reasoning", None)):
            part.reasoning_content = thought

    async def _create_completion(self, client: Any, **request: Any) -> Any:
        result = await self._send_completion(client, **request)
        if not request.get("stream") and getattr(result, "error", None) is not None:
            raise ValueError("Model provider rejected the response")
        return result

    async def _send_completion(self, client: Any, **request: Any) -> Any:
        return await client.chat.completions.create(**request)

    def _set_stream_usage(self, options: dict[str, Any]) -> None:
        if self._request_stream_usage:
            options["stream_options"] = {**(options.get("stream_options") or {}), "include_usage": True}

    async def _stream_chunks(self, response: Any) -> AsyncIterator[Any]:
        # The compatible client consumes [DONE] itself. At the Volc endpoint
        # closing the socket without a final choice must not commit partial tools.
        finished = False
        async for chunk in response:
            if getattr(chunk, "error", None) is not None:
                raise ValueError("Model provider rejected the stream")
            if root_finish := getattr(chunk, "finish_reason", None):
                if root_finish not in {"stop", "length", "tool_calls"}:
                    raise ValueError("Model provider rejected the stream")
                finished = True
                if not getattr(chunk, "choices", None):
                    chunk.choices = []
            if getattr(chunk, "choices", None):
                if self._require_finish_reason and chunk.choices[0].finish_reason:
                    finished = True
                self._normalize_part(chunk.choices[0].delta)
            yield chunk
        if self._require_finish_reason and not finished:
            raise ValueError("Incomplete model stream")

    def __init__(self, key: Any, model_name: str, base_url: str | None, **kwargs: Any) -> None:
        if self._use_openai_clients:
            provider = getattr(self, "_FACTORY_NAME", "")
            endpoint = base_url or ""
            base_url = ensure_api_version(base_url) or None
            timeout = int(os.environ.get("LLM_TIMEOUT_SECONDS", 600))
            attributed = getattr(self, "_FACTORY_NAME", None) == "aimlapi.com"
            options = model_client_options(base_url) if attributed and base_url else {"http_client": model_http.sdk_client(provider, endpoint)}
            async_options = model_client_options(base_url, asynchronous=True) if attributed and base_url else {"http_client": model_http.async_sdk_client(provider, endpoint)}
            self.client = OpenAI(api_key=key, base_url=base_url, timeout=timeout, max_retries=0, **options)
            self.async_client = AsyncOpenAI(api_key=key, base_url=base_url, timeout=timeout, max_retries=0, **async_options)
        self.model_name = model_name
        # Configure retry parameters
        self.max_retries = kwargs.get("max_retries", int(os.environ.get("LLM_MAX_RETRIES", 5)))
        self.base_delay = kwargs.get("retry_interval", float(os.environ.get("LLM_BASE_DELAY", 2.0)))
        self.max_rounds = kwargs.get("max_rounds", 5)
        self.is_tools = False
        self.tools = []
        self.toolcall_sessions = {}

    @property
    def keeps_tool_call_text(self) -> bool:
        """Whether broken or repeated argument fields reach our own checks, and every turn can be recorded."""
        kind = type(self)
        return self._use_openai_clients and kind._tool_response is Base._tool_response and kind.async_chat_with_tools is _AsyncToolChat.async_chat_with_tools

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        mode = thinking_type_from_config(gen_conf)
        if isinstance(gen_conf.get("thinking"), bool):
            mode = "enabled" if gen_conf["thinking"] else "disabled"
        gen_conf, request_options = _apply_model_family_policies(
            self.model_name,
            backend="base",
            gen_conf=gen_conf,
        )

        if "max_tokens" in gen_conf:
            del gen_conf["max_tokens"]

        gen_conf = {k: v for k, v in gen_conf.items() if k in ALLOWED_GEN_CONF_KEYS}
        if mode and self._thinking_field:
            body = request_options.setdefault("extra_body", {})
            if "chat_template_kwargs" not in body:
                body[self._thinking_field] = {"type": mode} if self._thinking_field == "thinking" else mode == "enabled"
        return {**gen_conf, **request_options}

    async def _async_chat_streamly(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[tuple[str, int]]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        logging.info("Model request messages=%d", len(history))

        request_kwargs = {"model": self.model_name, "messages": self._outbound_history(history), "stream": True, **gen_conf}
        stop = kwargs.get("stop")
        if stop:
            request_kwargs["stop"] = stop

        request_kwargs = chat_template_request_options(self.model_name, {**request_kwargs, "chat_template_kwargs": kwargs.get("chat_template_kwargs")})
        self._set_stream_usage(request_kwargs)
        response = await self._create_completion(self.async_client, **request_kwargs)

        usage = kwargs.get("_usage") or _StreamUsage()
        async with response:
            async for resp in self._stream_chunks(response):
                usage.observe(resp)
                if not resp.choices:
                    continue
                if not resp.choices[0].delta.content:
                    resp.choices[0].delta.content = ""
                _reasoning = getattr(resp.choices[0].delta, "reasoning_content", None) or getattr(resp.choices[0].delta, "reasoning", None)
                if kwargs.get("with_reasoning", True) and _reasoning:
                    yield f"<think>{_reasoning}</think>", 0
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

    def _messages_with_system(self, system: str | None, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if system and history and history[0].get("role") != "system":
            return [{"role": "system", "content": system}, *history]
        return history

    async def async_chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        history = self._messages_with_system(system, history)
        gen_conf = self._clean_conf(gen_conf)
        total_tokens = ChatTokens(0)
        for attempt in range(self.max_retries + 1):
            usage = _StreamUsage()
            emitted = False
            try:
                async with aclosing(self._async_chat_streamly(history, gen_conf, _usage=usage, **kwargs)) as stream:
                    async for answer, count in stream:
                        total_tokens = total_tokens.plus(count)
                        if answer or not isinstance(count, ChatTokens):
                            emitted |= bool(answer)
                            yield answer
                yield total_tokens
                return
            except Exception as error:
                total_tokens = total_tokens.plus(usage.total(error))
                failure = self._terminal_error(error) if emitted else await self._exceptions_async(error, attempt)
                if failure:
                    yield ChatStreamFailure(failure, total_tokens)
                    yield total_tokens
                    return

    def _exceptions(self, e, attempt) -> str | None:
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
        logging.error("Model request failed code=%s", error_code)
        return msg

    def _tool_client(self) -> _ToolChatClient:
        return self.async_client

    @asynccontextmanager
    async def _tool_response(self, history: list[dict[str, Any]], conf: dict[str, Any], *, stream: bool, allow_tools: bool, chat_template_kwargs: dict[str, Any] | None) -> AsyncIterator[Any]:
        options = chat_template_request_options(self.model_name, {**conf, "chat_template_kwargs": chat_template_kwargs})
        if stream:
            options["stream"] = True
            self._set_stream_usage(options)
        if allow_tools:
            options.update(tools=self.tools, tool_choice="auto")
        response = await self._create_completion(self._tool_client(), model=self.model_name, messages=self._outbound_history(history), **options)
        if stream:
            async with response:
                yield self._stream_chunks(response)
        else:
            if getattr(response, "choices", None):
                self._normalize_part(response.choices[0].message)
            yield response

    async def _async_chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        logging.info("Model request messages=%d", len(history))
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
        with_reasoning = kwargs.pop("with_reasoning", True)
        request_options = chat_template_request_options(self.model_name, {**gen_conf, **kwargs})
        response = await self._create_completion(self.async_client, model=self.model_name, messages=self._outbound_history(history), **request_options)

        tokens = _response_tokens(response)
        if not response.choices or not response.choices[0].message:
            return "", tokens
        message = response.choices[0].message
        self._normalize_part(message)
        ans = (message.content or "").strip()
        if with_reasoning and getattr(self, "_FACTORY_NAME", None) in ("Jina", "Mistral", "Perplexity"):
            if thought := getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None):
                ans = f"<think>{thought}</think>{ans}"
        if response.choices[0].finish_reason == "length":
            ans = self._length_stop(ans)
        return ans, tokens

    async def async_chat(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        history = self._messages_with_system(system, history)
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
    _request_stream_usage = True
    _FACTORY_NAME = "Xinference"

    def __init__(self, key=None, model_name="", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        super().__init__(key, model_name, base_url, **kwargs)


class HuggingFaceChat(Base):
    _request_stream_usage = True
    _FACTORY_NAME = "HuggingFace"

    def __init__(self, key=None, model_name="", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        super().__init__(key, model_name.split("___")[0], base_url, **kwargs)


class ModelScopeChat(Base):
    _thinking_alias = True
    _request_stream_usage = True
    _FACTORY_NAME = "ModelScope"

    def __init__(self, key=None, model_name="", base_url="", **kwargs):
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        base_url = ensure_api_version(base_url)
        super().__init__(key, model_name.split("___")[0], base_url, **kwargs)


class BaiChuanChat(Base):
    _FACTORY_NAME = "BaiChuan"
    _request_stream_usage = True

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
    _thinking_alias = True
    _thinking_field = "enable_thinking"
    _request_stream_usage = True
    _FACTORY_NAME = "LocalAI"

    def __init__(self, key: str | None, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        super().__init__(key or "empty", model_name.split("___")[0], base_url, **kwargs)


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


def huawei_chat_settings(key: str, model_name: str, base_url: str | None) -> tuple[str, str, str]:
    key = key.strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    legacy = model_name.lower() == "deepseek-v3"
    endpoint = ensure_api_version(base_url or "https://api.modelarts-maas.com", "v1" if legacy else "v2")
    return key, model_name.lower() if legacy else model_name, endpoint


class HuaweiCloudChat(Base):
    _request_stream_usage = True
    _FACTORY_NAME = "HuaweiCloud"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(*huawei_chat_settings(key, model_name, base_url), **kwargs)

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        options = super()._clean_conf(gen_conf)
        # ModelArts uses a native switch even for Qwen, not vLLM's template options.
        options.pop("extra_body", None)
        mode = thinking_type_from_config(gen_conf)
        model = self.model_name.lower()
        supported = ("deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v3.1", "deepseek-v3.2", "qwen3-235b-a22b", "qwen3-32b", "qwen3-30b-a3b", "glm-5", "kimi-k2.6")
        if not mode or not any(token in model for token in supported):
            return options
        body: dict[str, Any] = {}
        if mode == "enabled" and ("deepseek-v4-pro" in model or "deepseek-v4-flash" in model):
            effort = str(gen_conf.get("reasoning_effort") or "high").lower()
            if effort in {"none", "low", "medium"}:
                mode = "disabled"
            else:
                body["reasoning_effort"] = "max" if effort == "max" else "high"
        body["thinking"] = {"type": mode}
        return {**options, "extra_body": body}


class QiniuChat(Base):
    _request_stream_usage = True
    _FACTORY_NAME = "Qiniu"
    # Qiniu exposes two different wire formats on the same chat endpoint.
    _BOOLEAN_THINKING = {
        "qwen3-next-80b-a3b-thinking",
        "qwen3-235b-a22b-thinking-2507",
        "qwen3-max-2026-01-23",
        "qwen-turbo",
        "qwen3-32b",
        "qwen3-30b-a3b",
        "qwen3-30b-a3b-thinking-2507",
        "qwen3.5-397b-a17b",
        "qwen/qwen3.6-plus",
        "qwen/qwen3.7-max",
        "qwen/qwen3.6-27b",
        "qwen3.5-35b-a3b",
        "qwen3-vl-30b-a3b-thinking",
    }
    _TYPED_THINKING = {
        "deepseek/deepseek-v4-flash",
        "deepseek/deepseek-v4-pro",
        "moonshotai/kimi-k2.6",
        "z-ai/glm-5.1",
        "z-ai/glm-5",
        "minimax/minimax-m2.7",
        "minimax/minimax-m2.5",
        "minimax/minimax-m2.5-highspeed",
        "kimi-k2-thinking",
        "z-ai/glm-4.6",
        "deepseek/deepseek-v3.2-251201",
        "deepseek/deepseek-v3.2-exp-thinking",
        "deepseek/deepseek-v3.1-terminus-thinking",
        "deepseek-r1-0528",
        "deepseek-r1",
        "doubao-seed-1.6-flash",
        "doubao-seed-1.6",
        "doubao-seed-2.0-pro",
        "doubao-seed-2.0-lite",
        "doubao-seed-2.0-mini",
        "doubao-seed-2.0-code",
        "minimax-m1",
        "glm-4.5",
        "glm-4.5-air",
        "tencent/hy3-preview",
    }

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url or "https://api.qnaigc.com/v1", **kwargs)

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        options = super()._clean_conf(gen_conf)
        options.pop("extra_body", None)
        mode = thinking_type_from_config(gen_conf)
        if not mode:
            return options
        model = self.model_name.lower()
        effort = str(gen_conf.get("reasoning_effort") or "high").lower()
        if effort == "none":
            mode = "disabled"
        if model in self._BOOLEAN_THINKING:
            return {**options, "extra_body": {"enable_thinking": mode == "enabled"}}
        if model in self._TYPED_THINKING:
            body: dict[str, Any] = {"thinking": {"type": mode}}
            if mode == "enabled":
                body["reasoning_effort"] = "high" if effort in {"default", "max"} else effort
            options["extra_body"] = body
        return options


class JinaChat(Base):
    _thinking_field = "enable_thinking"
    _request_stream_usage = True
    _FACTORY_NAME = "Jina"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        endpoint = base_url or "https://api.jina.ai/v1"
        self._hosted = urlsplit(endpoint).hostname == "api.jina.ai"
        super().__init__(key, model_name, endpoint, **kwargs)

    def _outbound_history(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self._hosted:
            return history
        rules: list[str] = []
        for turn in history:
            if turn.get("role") != "system":
                break
            if not isinstance(turn.get("content"), str):
                return history
            rules.append(turn["content"])
        if not rules:
            return history
        remaining = history[len(rules) :]
        prefix = "\n\n".join(rules)
        if not remaining or remaining[0].get("role") != "user":
            return [{"role": "user", "content": prefix}, *remaining]
        first = remaining[0]
        content = first["content"]
        merged = [{"type": "text", "text": prefix}, *content] if isinstance(content, list) else prefix + "\n\n" + content
        return [{**first, "content": merged}, *remaining[1:]]

    async def _jina_events(self, response: Any) -> AsyncIterator[Any]:
        # The VLM can send native newline-delimited chunks. Consume the
        # already authorized response once, without reissuing the request.
        raw = getattr(response, "response", None)
        if raw is not None and raw.headers.get("content-type", "").split(";", 1)[0] in {"application/x-ndjson", "application/ndjson", "application/json"}:
            from openai.types.chat import ChatCompletionChunk

            async for line in raw.aiter_lines():
                if line.strip():
                    yield ChatCompletionChunk.model_validate_json(line)
        else:
            async for chunk in super()._stream_chunks(response):
                yield chunk

    async def _stream_chunks(self, response: Any) -> AsyncIterator[Any]:
        thinking = closed = False
        pending = ""
        end = "</think>"
        async for chunk in self._jina_events(response):
            if chunk.choices:
                delta = chunk.choices[0].delta
                if not closed and getattr(delta, "type", None) == "think":
                    thinking = True
                if thinking:
                    text = pending + (delta.content or "")
                    thought, marker, answer = text.partition(end)
                    pending = ""
                    if marker:
                        thinking, closed = False, True
                    else:
                        for size in range(len(end) - 1, 0, -1):
                            if text.endswith(end[:size]):
                                thought, pending = text[:-size], text[-size:]
                                break
                    delta.reasoning_content = thought
                    delta.content = answer
            yield chunk
        if thinking:
            raise ValueError("Incomplete Jina thinking section")


class VolcEngineChat(Base):
    _request_stream_usage = True
    _require_finish_reason = True
    _FACTORY_NAME = "VolcEngine"

    def __init__(self, key: str, model_name: str, base_url: str | None = "https://ark.cn-beijing.volces.com/api/v3", **kwargs: Any) -> None:
        base_url = base_url if base_url else "https://ark.cn-beijing.volces.com/api/v3"
        ark_api_key, model_name, _payload = decode_volc_key(key, model_name)
        super().__init__(ark_api_key, model_name, base_url, **kwargs)

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        mode = thinking_type_from_config(gen_conf)
        if isinstance(gen_conf.get("thinking"), bool):
            mode = "enabled" if gen_conf["thinking"] else "disabled"
        options = super()._clean_conf(gen_conf)
        if mode is None:
            return options
        if mode == "enabled":
            effort = str(gen_conf.get("reasoning_effort") or "medium").lower()
            if effort in ("none", "minimal"):
                mode, effort = "disabled", "minimal"
            elif effort in ("auto", "default"):
                effort = "medium"
            elif effort not in ("low", "medium", "high", "xhigh", "max"):
                raise ValueError("Invalid VolcEngine reasoning effort")
            options["reasoning_effort"] = effort
        options["extra_body"] = {"thinking": {"type": mode}}
        return options


class MistralChat(Base):
    _request_stream_usage = True
    _FACTORY_NAME = "Mistral"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        from mistralai.client import MistralClient

        from core.llm.mistral_auth import mistral_credentials

        key, _ = mistral_credentials(key)

        # The native SDK appends v1 itself. Async tools use the versioned OpenAI-compatible endpoint.
        endpoint = ensure_api_version(base_url) or "https://api.mistral.ai/v1"
        super().__init__(key, model_name, base_url=endpoint, **kwargs)
        self.client.close()
        self.client = MistralClient(api_key=key, endpoint=strip_trailing_segment(endpoint, "v1"))

    def _normalize_part(self, part: Any) -> None:
        if not isinstance(getattr(part, "content", None), list):
            return
        text: list[str] = []
        reasoning: list[str] = []
        for item in part.content:
            if not isinstance(item, dict):
                raise ValueError("Invalid Mistral content")
            if item.get("type") == "text":
                text.append(item.get("text", ""))
            elif item.get("type") == "thinking":
                for nested in item.get("thinking", []):
                    if nested.get("type") == "text":
                        reasoning.append(nested.get("text", ""))
        part.content = "".join(text)
        if reasoning:
            part.reasoning_content = "".join(reasoning)

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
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
        return ans, chat_tokens_from_response(response)

    def chat_streamly(self, system: str | None, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> Iterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        gen_conf = self._clean_conf(gen_conf)
        ans = ""
        usage = _StreamUsage()
        try:
            response = self.client.chat_stream(model=self.model_name, messages=history, **gen_conf, **kwargs)
            for resp in response:
                usage.observe(resp)
                if not resp.choices or not resp.choices[0].delta.content:
                    continue
                ans = resp.choices[0].delta.content
                usage.count_content(resp, ans)
                if resp.choices[0].finish_reason == "length":
                    if is_chinese(ans):
                        ans += LENGTH_NOTIFICATION_CN
                    else:
                        ans += LENGTH_NOTIFICATION_EN
                yield ans

        except openai.APIError as e:
            yield ans + "\n**ERROR**: " + str(e)

        yield usage.total()


class LmStudioChat(Base):
    _thinking_field = "thinking"
    _request_stream_usage = True
    _FACTORY_NAME = "LM-Studio"

    def __init__(self, key: str | None, model_name: str, base_url: str | None, **kwargs: Any) -> None:
        if not base_url:
            raise ValueError("Local llm url cannot be None")
        super().__init__(key or "lm-studio", model_name, base_url, **kwargs)


class OpenAI_APIChat(Base):
    _request_stream_usage = True
    _FACTORY_NAME = "OpenAI-API-Compatible"

    def __init__(self, key, model_name, base_url, **kwargs):
        if not base_url:
            raise ValueError("url cannot be None")
        model_name = model_name.split("___")[0]
        # 与同厂商的 embedding / vision / rerank 通道保持一致：同一个 base_url
        # 不该在四种模型类型上被解释成四个不同地址
        super().__init__(key, model_name, ensure_api_version(base_url), **kwargs)


class VLLMChat(OpenAI_APIChat):
    _FACTORY_NAME = "VLLM"


class NewAPIChat(Base):
    _FACTORY_NAME = "New API"
    _use_openai_clients = False

    def __init__(self, key: str, model_name: str, base_url: str, **kwargs: Any) -> None:
        from core.llm import new_api

        super().__init__(key, new_api.wire_name(model_name), base_url, **kwargs)
        self.client = new_api.sync_client(key, base_url)
        self.async_client = new_api.async_client(key, base_url)
        # This chat instance owns retries. Other New API modalities keep
        # their independent transport policies.
        self.async_client.max_retries = 0


class PerplexityChat(Base):
    """Sonar uses the OpenAI response format on its own endpoint."""

    _request_stream_usage = True
    _FACTORY_NAME = "Perplexity"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url or "https://api.perplexity.ai/v1", **kwargs)

    async def _send_completion(self, client: Any, **request: Any) -> Any:
        from openai.types.chat import ChatCompletion, ChatCompletionChunk

        # Keep transport options outside the model payload, just as the SDK does.
        body = {**(request.pop("extra_body", None) or {}), **request}
        options = {key.removeprefix("extra_"): body.pop(key) for key in ("extra_headers", "extra_query", "timeout") if key in body}
        return await client.post("/sonar", body=body, options=options, cast_to=ChatCompletion, stream=bool(body.get("stream")), stream_cls=openai.AsyncStream[ChatCompletionChunk])


class Xiaomi(Base):
    _request_stream_usage = True
    _FACTORY_NAME = "Xiaomi"

    async def _send_completion(self, client: Any, **request: Any) -> Any:
        headers = {name: value for name, value in (request.get("extra_headers") or {}).items() if name.lower() not in {"authorization", "api-key"}}
        request["extra_headers"] = {**headers, "api-key": client.api_key, "Authorization": openai.Omit()}
        return await super()._send_completion(client, **request)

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
    _request_stream_usage = True
    _FACTORY_NAME = "XunFei Spark"
    _maas_endpoint = "https://maas-api.cn-huabei-1.xf-yun.com/v2"
    _spark_endpoint = "https://spark-api-open.xf-yun.com"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        if not isinstance(key, str) or not key.strip() or key.lstrip().startswith("["):
            raise ValueError("Spark requires a single API key")
        if key.lstrip().startswith("{"):
            try:
                payload = json.loads(key)
            except ValueError:
                raise ValueError("Invalid Spark speech credentials") from None
            required = ("spark_app_id", "spark_api_key", "spark_api_secret", "spark_api_password")
            if not isinstance(payload, dict) or not all(isinstance(payload.get(field), str) and payload[field].strip() for field in required):
                raise ValueError("Spark requires an updated API key or complete speech credentials")
            key = payload["spark_api_password"]
        endpoint = (base_url or self._maas_endpoint).rstrip("/")
        retired = {"Spark-Max", "Spark-Max-32K", "Spark-Pro", "Spark-Pro-128K", "Spark-Lite", "Spark-4.0-Ultra"}
        if model_name in retired or (endpoint in {self._maas_endpoint, self._maas_endpoint.removesuffix("/v2")} and not model_name.startswith("spark-x2.")):
            raise ValueError("Spark requires the current model ID and its authorized endpoint")
        self._use_x2_for_tools = model_name == "spark-x" and endpoint == self._spark_endpoint
        if self._use_x2_for_tools:
            endpoint += "/v2"
        super().__init__(key.strip(), model_name, endpoint, **kwargs)

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        conf = super()._clean_conf(gen_conf)
        if self.model_name.startswith("spark-x2.") and gen_conf.get("max_tokens"):
            conf["max_completion_tokens"] = gen_conf["max_tokens"]
        if mode := thinking_type_from_config(gen_conf):
            conf["extra_body"] = {"thinking": {"type": mode}}
        return conf

    def _tool_client(self) -> AsyncOpenAI:
        if self._use_x2_for_tools:
            return self.async_client.with_options(base_url=self._spark_endpoint + "/x2")
        return self.async_client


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
            if (limit := output_token_limit(gen_conf)) is not None:
                gen_conf["max_output_tokens"] = limit
            for k in list(gen_conf.keys()):
                if k not in ["temperature", "top_p", "max_output_tokens", "thinking_budget"]:
                    del gen_conf[k]
        return gen_conf

    def _messages_with_system(self, system: str | None, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if "claude" in self.model_name:
            return super()._messages_with_system(system, history)
        return with_system_instruction(system, history)

    @staticmethod
    def _claude_history(history: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        first = history[0] if history else {}
        return first["content"] if first.get("role") == "system" else "", [item for item in history if item["role"] != "system"]

    def _gemini_request(self, history: list[dict[str, Any]], gen_conf: dict[str, Any]) -> tuple[list[Any], Any]:
        from google.genai.types import GenerateContentConfig, ThinkingConfig

        contents, instruction = google_history(history)
        options = self._clean_conf(dict(gen_conf))
        config = GenerateContentConfig(
            system_instruction=instruction,
            thinking_config=ThinkingConfig(thinking_budget=options.pop("thinking_budget", 0)),
            **options,
        )
        return contents, config

    def _chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if "claude" in self.model_name:
            system, history = self._claude_history(history)
            gen_conf = self._clean_conf(gen_conf)
            try:
                response = self.client.messages.create(
                    model=self.model_name,
                    messages=history,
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

        contents, config = self._gemini_request(history, gen_conf)
        try:
            response = self.client.models.generate_content(model=self.model_name, contents=contents, config=config)
        except Exception as error:
            raise vertex_request_error(error) from None

        return response.text, chat_tokens_from_response(response)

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
            usage = _StreamUsage()
            contents, config = self._gemini_request(self._messages_with_system(system, history), gen_conf)
            try:
                for chunk in self.client.models.generate_content_stream(
                    model=self.model_name,
                    contents=contents,
                    config=config,
                ):
                    usage.observe(chunk)
                    if text := chunk.text:
                        usage.count_content(chunk, text)
                        yield text
            except Exception as e:
                yield "\n**ERROR**: " + str(vertex_request_error(e))
                yield 0
                return

            yield usage.total()

    async def _async_chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        if "claude" in self.model_name:
            system, history = self._claude_history(history)
            gen_conf = self._clean_conf(dict(gen_conf or {}))
            try:
                message = await self.async_client.messages.create(model=self.model_name, messages=history, system=system, stream=False, **gen_conf)
            except Exception as error:
                raise vertex_request_error(error) from None
            return "".join(block.text for block in message.content if block.type == "text"), message.usage.input_tokens + message.usage.output_tokens

        contents, config = self._gemini_request(history, gen_conf)
        try:
            response = await self.client.aio.models.generate_content(model=self.model_name, contents=contents, config=config)
        except Exception as error:
            raise vertex_request_error(error) from None
        answer = response.text or ""
        usage = chat_tokens_from_response(response)
        return answer, usage if usage.calls else num_tokens_from_string(answer)

    async def _async_chat_streamly(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[tuple[str, int]]:
        if "claude" in self.model_name:
            system, history = self._claude_history(history)
            gen_conf = self._clean_conf(dict(gen_conf or {}))
            try:
                async with self.async_client.messages.stream(model=self.model_name, messages=history, system=system, **gen_conf) as stream:
                    async for text in stream.text_stream:
                        yield text, num_tokens_from_string(text)
            except Exception as error:
                raise vertex_request_error(error) from None
            return

        contents, config = self._gemini_request(history, gen_conf)
        try:
            chunks = await self.client.aio.models.generate_content_stream(model=self.model_name, contents=contents, config=config)
            usage = _StreamUsage()
            async with aclosing(chunks):
                async for chunk in chunks:
                    usage.observe(chunk)
                    if text := chunk.text:
                        usage.count_content(chunk, text)
                        yield text, 0
            yield "", usage.total()
        except Exception as error:
            raise vertex_request_error(error) from None


class TokenPonyChat(Base):
    _request_stream_usage = True
    _FACTORY_NAME = "TokenPony"

    def __init__(self, key, model_name, base_url="https://ragflow.vip-api.tokenpony.cn/v1", **kwargs):
        if not base_url:
            base_url = "https://ragflow.vip-api.tokenpony.cn/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class N1nChat(Base):
    _thinking_field = "thinking"
    _request_stream_usage = True
    _FACTORY_NAME = "n1n"

    def __init__(self, key, model_name, base_url="https://api.n1n.ai/v1", **kwargs):
        if not base_url:
            base_url = "https://api.n1n.ai/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class AvianChat(Base):
    _FACTORY_NAME = "Avian"
    _request_stream_usage = True

    def __init__(self, key, model_name, base_url="https://api.avian.io/v1", **kwargs):
        if not base_url:
            base_url = "https://api.avian.io/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class AstraflowChat(Base):
    _FACTORY_NAME = "Astraflow"
    _request_stream_usage = True

    def __init__(self, key, model_name, base_url="https://api-us-ca.umodelverse.ai/v1", **kwargs):
        if not base_url:
            base_url = "https://api-us-ca.umodelverse.ai/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class AstraflowCNChat(Base):
    _FACTORY_NAME = "Astraflow-CN"
    _request_stream_usage = True

    def __init__(self, key, model_name, base_url="https://api.modelverse.cn/v1", **kwargs):
        if not base_url:
            base_url = "https://api.modelverse.cn/v1"
        super().__init__(key, model_name, base_url, **kwargs)


class GreenPTChat(Base):
    _thinking_field = "thinking"
    _request_stream_usage = True
    _FACTORY_NAME = "GreenPT"
    _require_finish_reason = True

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url=greenpt_endpoint(base_url), **kwargs)


class AIMLAPIChat(Base):
    _FACTORY_NAME = "aimlapi.com"

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url=aimlapi_endpoint(base_url), **kwargs)


class FuturMixChat(Base):
    _FACTORY_NAME = "FuturMix"
    _request_stream_usage = True

    def __init__(self, key: str, model_name: str, base_url: str | None = None, **kwargs: Any) -> None:
        super().__init__(key, model_name, base_url or "https://futurmix.ai/v1", **kwargs)


def _aliyun_tool_choice(model_name: str, history: list[dict[str, Any]], configured: Any) -> Any:
    """Avoid reissuing an automatic Flash call after receiving this turn's results."""
    if isinstance(configured, dict) or (isinstance(configured, str) and configured.strip().lower() not in {"", "auto"}):
        return configured
    if model_name.rsplit("/", 1)[-1].strip().lower().startswith("qwen-flash"):
        for message in reversed(history):
            if message.get("role") == "user":
                break
            if message.get("role") == "tool" and message.get("tool_call_id"):
                return "none"
    return "auto"


_OPENAI_CHAT_PREFIXES = frozenset({"openai/", "groq/", "deepinfra/", "nvidia_nim/", "together_ai/", "xai/", "deepseek/", "dashscope/", "moonshot/"})


def _azure_chat_credentials(key: str) -> tuple[str, str]:
    """Reject malformed instance settings before passing credentials to the SDK."""
    if key.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(key)
        except ValueError:
            raise ValueError("Invalid Azure chat credentials") from None
        if not isinstance(payload, dict):
            raise ValueError("Invalid Azure chat credentials")
        api_key, version = resolve_azure_credentials(payload)
    else:
        api_key, version = resolve_azure_credentials(key)
    if not api_key.strip() or api_key.lstrip().startswith(("{", "[")) or "\n" in api_key or "\r" in api_key:
        raise ValueError("Invalid Azure chat credentials")
    if version not in {"latest", "preview"}:
        value = version.removesuffix("-preview")
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise ValueError("Invalid Azure chat API version") from None
    return api_key.strip(), version


class LiteLLMBase(_AsyncToolChat):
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
        "OrcaRouter",
        "TokenHub",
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
        # The active OpenAI chat adapter uses LiteLLM, including during connection probes.
        if self.provider == SupportedLiteLLMProvider.OpenAI:
            self.base_url = ensure_api_version(base_url or self.base_url)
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
            self.api_key, self.api_version = _azure_chat_credentials(key)
        elif self.provider == SupportedLiteLLMProvider.MiniMax:
            self.api_key, self.group_id = decode_minimax_key(key)
            self.base_url = base_url or FACTORY_DEFAULT_BASE_URL[self.provider]

    def _terminal_error(self, e: Exception, error_code: str | None = None) -> str:
        if self.provider == SupportedLiteLLMProvider.Nvidia and not isinstance(e, TaskCanceledException):
            detail = str(e).lower()
            if "function" in detail and "not found for account" in detail:
                return super()._terminal_error(
                    ValueError("NVIDIA endpoint is unavailable or deprecated. Refresh the provider model list and select an active Free Endpoint."), LLMErrorCode.ERROR_MODEL
                )
        return super()._terminal_error(e, error_code)

    def _clean_conf(self, gen_conf: dict[str, Any]) -> dict[str, Any]:
        gen_conf, _ = _apply_model_family_policies(
            self.model_name,
            backend="litellm",
            provider=self.provider,
            gen_conf=gen_conf,
        )

        cleaned = {key: value for key, value in gen_conf.items() if key in LITELLM_ALLOWED_GEN_CONF_KEYS}
        if self.provider == SupportedLiteLLMProvider.DeepSeek:
            # LiteLLM does not translate max_completion_tokens for DeepSeek.
            limit = cleaned.pop("max_completion_tokens", None)
            if limit is None:
                limit = gen_conf.get("max_tokens")
            if isinstance(limit, str) and limit.strip().isdecimal():
                try:
                    limit = int(limit)
                except ValueError:
                    return cleaned
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                cleaned["max_tokens"] = limit
        return cleaned

    def _clean_request(self, gen_conf: dict[str, Any], kwargs: dict[str, Any]) -> dict[str, Any]:
        # Resolve both spellings before filtering, including options supplied
        # directly to a chat invocation. kwargs belongs to this call only.
        if self.provider == SupportedLiteLLMProvider.DeepSeek:
            limits = {key: kwargs.pop(key) for key in ("max_tokens", "max_completion_tokens") if key in kwargs}
            gen_conf = {**gen_conf, **limits}
        return self._clean_conf(gen_conf)

    def _need_reasoning_content_back(self) -> bool:
        return self.provider == SupportedLiteLLMProvider.DeepSeek

    def _minimax_content(self) -> MiniMaxContent | None:
        return MiniMaxContent() if self.provider == SupportedLiteLLMProvider.MiniMax else None

    @asynccontextmanager
    async def _completion(self, completion_args: dict[str, Any]) -> AsyncIterator[Any]:
        """Own the provider HTTP client through response and stream consumption.

        LiteLLM does not put extra_query on the URL: 1.82.5 and 1.111.1 both
        send it inside the JSON body (measured against a local upstream).
        A request hook adds encoded query values after SDK endpoint construction;
        SDK default_query would rename repeated keys and drop empty values.
        """
        async with AsyncExitStack() as stack:
            options = _move_litellm_provider_body_fields(self.provider, dict(completion_args))
            # LiteLLM removes nulls when cleaning OpenAI messages. The SDK's
            # extra body is applied after that pass, preserving the required
            # assistant content key on tool continuations.
            if (self.prefix in _OPENAI_CHAT_PREFIXES or self.provider == SupportedLiteLLMProvider.Azure_OpenAI) and any(
                msg.get("role") == "assistant" and msg.get("tool_calls") and "content" in msg and msg["content"] is None for msg in options["messages"]
            ):
                options["extra_body"] = {**(options.get("extra_body") or {}), "messages": options["messages"]}
            if self.provider == SupportedLiteLLMProvider.MiniMax:
                query = options.pop("extra_query", {})

                async def apply_query(request: httpx2.Request) -> None:
                    request.url = request.url.copy_merge_params(query)

                http_client = MiniMaxClient(
                    event_hooks={"request": [apply_query]}, transport=model_http.AsyncSDKTransport(provider=self.provider, base_url=self.base_url), trust_env=False, follow_redirects=False
                )
                stack.enter_context(http_client.provider_errors())
                client = AsyncOpenAI(api_key=self.api_key, base_url=options["api_base"], http_client=http_client, timeout=self.timeout, max_retries=0)
                options["client"] = await stack.enter_async_context(client)
            elif self.prefix in _OPENAI_CHAT_PREFIXES and options.get("api_base"):
                client = AsyncOpenAI(
                    api_key=self.api_key or "empty", base_url=options["api_base"], http_client=model_http.async_sdk_client(self.provider, self.base_url), timeout=self.timeout, max_retries=0
                )
                options["client"] = await stack.enter_async_context(client)
            elif self.prefix == "azure/" and options.get("api_base"):
                azure_client = AsyncAzureOpenAI(
                    api_key=self.api_key, azure_endpoint=options["api_base"], api_version=options["api_version"], http_client=model_http.async_sdk_client(), timeout=self.timeout, max_retries=0
                )
                options["client"] = await stack.enter_async_context(azure_client)
            elif self.prefix in {"gemini/", "anthropic/", "cohere_chat/", "ollama_chat/"} and options.get("api_base"):
                from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

                handler = AsyncHTTPHandler(
                    timeout=self.timeout,
                    transport=model_http.AsyncModelTransport(allow_private=model_http.local_driver(self.provider, self.base_url), provider=self.provider, base_url=self.base_url),
                    follow_redirects=False,
                )
                stack.push_async_callback(handler.client.aclose)
                options["client"] = handler

            response = await litellm.acompletion(**options, drop_params=True, timeout=self.timeout)
            if options.get("stream"):
                # Close even when the consumer aborts before exhausting the
                # SDK iterator, and before any retry opens a new stream.
                if hasattr(response, "__aenter__"):
                    response = await stack.enter_async_context(response)
                elif hasattr(response, "aclose"):
                    stack.push_async_callback(response.aclose)
            elif self.provider == SupportedLiteLLMProvider.MiniMax and getattr(response, "choices", None):
                message = response.choices[0].message
                if message and isinstance(message.content, str):
                    message.content = clean_minimax_content(message.content)
            yield response

    async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        hist = list(history) if history else []
        if system:
            if not hist or hist[0].get("role") != "system":
                hist.insert(0, {"role": "system", "content": system})

        for attempt in range(self.max_retries + 1):
            try:
                return await self._async_chat(hist, gen_conf, **kwargs)
            except Exception as error:
                failure = await self._exceptions_async(error, attempt)
                if failure:
                    return failure, 0
        raise AssertionError("Unreachable after the last model request")

    async def _async_chat(self, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        logging.info("Model request messages=%d", len(history))
        modern_openai_limit = self.provider in {SupportedLiteLLMProvider.OpenAI, SupportedLiteLLMProvider.Azure_OpenAI} and uses_modern_openai_parameters(self.model_name)
        if modern_openai_limit:
            gen_conf, kwargs = _apply_model_family_policies(self.model_name, backend="litellm", provider=self.provider, gen_conf=gen_conf, request_kwargs=kwargs)
        gen_conf = self._clean_request(gen_conf, kwargs)
        if "extra_body" in gen_conf and "extra_body" in kwargs:
            kwargs["extra_body"] = {**gen_conf["extra_body"], **kwargs["extra_body"]}

        with_reasoning = kwargs.pop("with_reasoning", False)
        completion_args = self._construct_completion_args(history=history, stream=False, tools=False, **{**gen_conf, **kwargs})
        async with self._completion(completion_args) as response:
            tokens = _response_tokens(response)
            if not response.choices or not (message := response.choices[0].message):
                return "", tokens
            ans = (message.content or "").strip()
            if ans and response.choices[0].finish_reason == "length":
                ans = self._length_stop(ans)
            if with_reasoning and self.provider in {SupportedLiteLLMProvider.StepFun, SupportedLiteLLMProvider.LongCat, SupportedLiteLLMProvider.Groq, SupportedLiteLLMProvider.Upstage}:
                if thought := self._reasoning_text(message):
                    ans = f"<think>{thought}</think>{ans}"
            return ans, tokens

    def _reasoning_text(self, message: Any) -> str:
        reasoning = getattr(message, "reasoning", None)
        content = getattr(message, "reasoning_content", None)
        if self.provider in {SupportedLiteLLMProvider.StepFun, SupportedLiteLLMProvider.OpenRouter, SupportedLiteLLMProvider.Upstage}:
            return reasoning or content or ""
        return content or reasoning or ""

    async def async_chat_streamly(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> AsyncIterator[str | int]:
        gen_conf = deepcopy(gen_conf) if gen_conf is not None else {}
        if system and history and history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": system})
        logging.info("Model request messages=%d", len(history))
        gen_conf = self._clean_request(gen_conf, kwargs)
        total_tokens = ChatTokens(0)

        request_options = {key: kwargs[key] for key in ("extra_headers", "extra_query", "chat_template_kwargs") if key in kwargs}
        completion_args = self._construct_completion_args(history=history, stream=True, tools=False, **{**gen_conf, **request_options})
        stop = kwargs.get("stop")
        if stop:
            completion_args["stop"] = stop

        for attempt in range(self.max_retries + 1):
            emitted = False
            usage = _StreamUsage()
            cleaner = self._minimax_content()
            try:
                async with self._completion(completion_args) as stream:
                    async for resp in stream:
                        usage.observe(resp)
                        if not hasattr(resp, "choices") or not resp.choices:
                            continue

                        delta = resp.choices[0].delta
                        if not hasattr(delta, "content") or delta.content is None:
                            delta.content = ""

                        usage.count_content(resp, delta.content)
                        finish_reason = getattr(resp.choices[0], "finish_reason", None)
                        content = delta.content
                        if cleaner is not None:
                            content = cleaner.feed(content)
                            if finish_reason:
                                content += cleaner.flush()
                        _reasoning = self._reasoning_text(delta)
                        if kwargs.get("with_reasoning", True) and _reasoning:
                            ans = f"<think>{_reasoning}</think>"
                        else:
                            ans = content

                        if finish_reason == "length":
                            if is_chinese(ans):
                                ans += LENGTH_NOTIFICATION_CN
                            else:
                                ans += LENGTH_NOTIFICATION_EN

                        emitted |= bool(ans)
                        yield ans
                        if kwargs.get("with_reasoning", True) and _reasoning and content:
                            yield content
                if cleaner is not None and (tail := cleaner.flush()):
                    yield tail
                yield total_tokens.plus(usage.total())
                return
            except Exception as error:
                total_tokens = total_tokens.plus(usage.total(error))
                failure = self._terminal_error(error) if emitted else await self._exceptions_async(error, attempt)
                if failure:
                    yield ChatStreamFailure(failure, total_tokens)
                    yield total_tokens
                    return

    @asynccontextmanager
    async def _tool_response(self, history: list[dict[str, Any]], conf: dict[str, Any], *, stream: bool, allow_tools: bool, chat_template_kwargs: dict[str, Any] | None) -> AsyncIterator[Any]:
        options = self._construct_completion_args(history=history, stream=stream, tools=allow_tools, **{**conf, "chat_template_kwargs": chat_template_kwargs})
        if stream and self.provider == SupportedLiteLLMProvider.Cohere and not self.model_name.startswith("cohere_chat/v1/"):
            from core.llm.cohere_tools import stream_tools

            async with stream_tools(options, self.timeout) as response:
                yield response
            return
        async with self._completion(options) as response:
            yield response

    def _construct_completion_args(self, history: list[dict[str, Any]], stream: bool, tools: bool, **kwargs: Any) -> dict[str, Any]:
        if self.provider in {SupportedLiteLLMProvider.Anthropic, SupportedLiteLLMProvider.Bedrock}:
            apply_claude_sampling_policy(self.model_name.lower(), kwargs)
        completion_args = {
            "model": self.model_name,
            "messages": history,
            "api_key": self.api_key,
            **kwargs,
            "num_retries": 0,
            "max_retries": 0,
        }
        # An explicit value, including an empty string, wins over the
        # per-turn identifier and can opt out of forwarding it.
        if "user" not in completion_args and (request_user := current_llm_user()):
            completion_args["user"] = request_user
        if stream:
            completion_args["stream"] = True
            # Earlier Azure versions reject this field. A request never
            # retries against a different deployment or API version.
            if self.provider != SupportedLiteLLMProvider.Azure_OpenAI or self.api_version[:10] >= "2024-09-01":
                completion_args["stream_options"] = {"include_usage": True}
            else:
                completion_args.pop("stream_options", None)
            # LiteLLM drops the usage option on these OpenAI-compatible
            # adapters unless it is included in the request's allowlist.
            if self.provider in {
                SupportedLiteLLMProvider.Nvidia,
                SupportedLiteLLMProvider.DeepInfra,
                SupportedLiteLLMProvider.OrcaRouter,
                SupportedLiteLLMProvider.TokenHub,
                SupportedLiteLLMProvider.TogetherAI,
                SupportedLiteLLMProvider.xAI,
                SupportedLiteLLMProvider.Upstage,
                SupportedLiteLLMProvider.ZHIPU_AI,
            }:
                completion_args["allowed_openai_params"] = ["stream_options"]
        if tools and self.tools:
            choice = "auto"
            if self.provider in {SupportedLiteLLMProvider.Tongyi_Qianwen, SupportedLiteLLMProvider.Dashscope}:
                choice = _aliyun_tool_choice(self.model_name, history, kwargs.get("tool_choice"))
            completion_args.update(tools=self.tools, tool_choice=choice)
        # Native LiteLLM integrations do not need a default override. Never
        # discard a selected instance's endpoint when replaying its tool turn.
        if self.provider in FACTORY_DEFAULT_BASE_URL or (
            self.base_url
            and self.provider
            in {
                SupportedLiteLLMProvider.DeepInfra,
                SupportedLiteLLMProvider.Groq,
                SupportedLiteLLMProvider.Nvidia,
                SupportedLiteLLMProvider.TogetherAI,
                SupportedLiteLLMProvider.xAI,
                SupportedLiteLLMProvider.Cohere,
                SupportedLiteLLMProvider.Gemini,
            }
        ):
            completion_args["api_base"] = gemini_base(self.base_url) if self.provider == SupportedLiteLLMProvider.Gemini else self.base_url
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
        return chat_template_request_options(
            self.model_name, completion_args, native_qwen=self.provider in {SupportedLiteLLMProvider.Dashscope, SupportedLiteLLMProvider.Tongyi_Qianwen, SupportedLiteLLMProvider.SILICONFLOW}
        )


class RAGconChat(Base):
    """
    RAGcon Chat Provider - routes through LiteLLM proxy

    All model types are handled through a unified LiteLLM endpoint.
    Default Base URL: https://connect.ragcon.com/v1
    """

    _request_stream_usage = True
    _FACTORY_NAME = "RAGcon"

    def __init__(self, key, model_name, base_url=None, **kwargs):
        if not base_url:
            base_url = "https://connect.ragcon.com/v1"

        super().__init__(key, model_name, base_url, **kwargs)
