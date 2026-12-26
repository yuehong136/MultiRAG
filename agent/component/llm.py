#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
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
import json
import logging
import os
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, nullcontext
from copy import deepcopy
from functools import partial
from typing import Any

import json_repair
from jsonschema import Draft202012Validator, SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from agent.component.base import ComponentBase, ComponentParamBase
from api.db.db_models import db_connection
from api.db.joint_services.tenant_model_service import get_model_config_by_type_and_name, get_tenant_default_model_by_type, resolve_agent_chat_instance, resolve_model_type
from api.db.services.dialog_service import _stream_with_think_delta
from api.db.services.llm_service import LLMBundle
from api.db.services.provider_model_resolution import extractor_model_id
from common.asyncio_utils import finish_owned_work
from common.connection_utils import timeout
from common.constants import LLMType
from common.exceptions import TaskCanceledException
from core.prompts.generator import citation_prompt, message_fit_in, structured_output_prompt, tool_call_summary

_EMPTY_PROMPT_ERROR = "**ERROR**: LLM user message is empty after prompt fitting; check model max_tokens context setting"
_EMPTY_PROMPT_NOTICE = "The user message is empty after prompt fitting. Check the model context limit."


class LLMParam(ComponentParamBase):
    """
    Define the LLM component parameters.
    """

    def __init__(self) -> None:
        super().__init__()
        self.llm_id = ""
        self.sys_prompt = ""
        self.prompts = [{"role": "user", "content": "{sys.query}"}]
        self.max_tokens = 0
        self.temperature = 0
        self.top_p = 0
        self.presence_penalty = 0
        self.frequency_penalty = 0
        self.output_structure = None
        self.cite = True
        self.visual_files_var = None
        self.thinking = ""

    def check(self, *, require_model: bool = True) -> None:
        self.check_decimal_float(float(self.temperature), "[Agent] Temperature")
        self.check_decimal_float(float(self.presence_penalty), "[Agent] Presence penalty")
        self.check_decimal_float(float(self.frequency_penalty), "[Agent] Frequency penalty")
        self.check_nonnegative_number(int(self.max_tokens), "[Agent] Max tokens")
        self.check_decimal_float(float(self.top_p), "[Agent] Top P")
        if require_model:
            self.check_empty(self.llm_id, "[Agent] LLM")
        self.check_empty(self.prompts, "[Agent] User prompt")

    def gen_conf(self) -> dict[str, Any]:
        conf: dict[str, Any] = {}

        def get_attr(nm: str) -> Any:
            try:
                return getattr(self, nm)
            except Exception:
                pass

        if int(self.max_tokens) > 0 and get_attr("maxTokensEnabled"):
            conf["max_tokens"] = int(self.max_tokens)
        if get_attr("temperatureEnabled") and float(self.temperature) >= 0:
            conf["temperature"] = float(self.temperature)
        if float(self.top_p) > 0 and get_attr("topPEnabled"):
            conf["top_p"] = float(self.top_p)
        if float(self.presence_penalty) > 0 and get_attr("presencePenaltyEnabled"):
            conf["presence_penalty"] = float(self.presence_penalty)
        if float(self.frequency_penalty) > 0 and get_attr("frequencyPenaltyEnabled"):
            conf["frequency_penalty"] = float(self.frequency_penalty)
        if isinstance(self.thinking, str) and self.thinking and self.thinking != "default":
            conf["thinking"] = self.thinking
        return conf


class LLM(ComponentBase):
    component_name = "LLM"
    _model_diagnostic: str | None = None

    def set_output(self, key: str, value: Any) -> None:
        # A goto branch can read _ERROR directly, copy it into another variable
        # or include it in history. Only the owner may see the original cause.
        if key == "_ERROR" and self.component_name in {"LLM", "Agent"}:
            self._model_diagnostic = str(value) if value else None
            if value:
                super().set_output("content", None)
                if value == _EMPTY_PROMPT_ERROR:
                    value = _EMPTY_PROMPT_NOTICE
                elif value not in ("Task has been canceled", "Stream was not consumed.", "Model stream failed.", _EMPTY_PROMPT_NOTICE):
                    value = "Model execution failed."
        super().set_output(key, value)

    def error(self) -> str | None:
        visible = super().error()
        return self._model_diagnostic if visible and self._model_diagnostic else visible

    def __init__(self, canvas: Any, component_id: str, param: ComponentParamBase) -> None:
        super().__init__(canvas, component_id, param)
        if previous_error := self.error():
            # Older interrupted snapshots can still carry a provider diagnostic.
            self.set_output("_ERROR", previous_error)
        self.chat_mdl = None
        self.imgs: list[str] = []
        self._model_selection: tuple[str, str, str, dict[str, Any]] | None = None
        if self.component_name == "Extractor":
            # Disabled extractors and pre-enriched rows require no model or database.
            return
        try:
            self.chat_mdl, self._model_selection = self._load_chat_model()
        except LookupError as e:
            logging.warning("LLM component %s: model '%s' not found, will fail at run time: %s", component_id, self._param.llm_id, type(e).__name__)

    def _bundle_options(self) -> dict[str, Any]:
        return {"max_retries": self._param.max_retries, "retry_interval": self._param.delay_after_error}

    def _configure_chat_model(self, bundle: LLMBundle) -> None:
        """Allow Agent to attach its existing tool session after a switch."""

    def _load_chat_model(self) -> tuple[LLMBundle, tuple[str, str, str, dict[str, Any]]]:
        tenant_id, reference = self._canvas.get_tenant_id(), self._param.llm_id
        with db_connection() as db:
            # Resolve on every invocation, even when reusing a provider, so a
            # disabled or foreign registration cannot keep using a cached key.
            if self.component_name == "Extractor" and not reference:
                model_type = LLMType.CHAT.value
                config = get_tenant_default_model_by_type(db, tenant_id, model_type)
            else:
                if self.component_name == "Extractor":
                    reference = extractor_model_id(db, tenant_id, reference)
                try:
                    model_types = resolve_model_type(db, tenant_id, reference)
                except LookupError:
                    if self.component_name not in {"Agent", "Categorize"}:
                        raise
                    reference = resolve_agent_chat_instance(db, tenant_id, reference)
                    model_types = resolve_model_type(db, tenant_id, reference)
                if self.imgs and LLMType.IMAGE2TEXT.value in model_types:
                    model_type = LLMType.IMAGE2TEXT.value
                elif LLMType.CHAT.value in model_types:
                    model_type = LLMType.CHAT.value
                elif self.component_name != "Categorize" and LLMType.IMAGE2TEXT.value in model_types:
                    model_type = LLMType.IMAGE2TEXT.value
                else:
                    raise LookupError("A chat or vision model is required")
                config = get_model_config_by_type_and_name(db, tenant_id, model_type, reference)
            # Token accounting changes every call. Runtime configuration,
            # including rotated credentials and tool capability, must refresh.
            runtime_config = {key: value for key, value in config.items() if key not in {"used_tokens", "create_time", "create_date", "update_time", "update_date"}}
            options = self._bundle_options()
            selection = (tenant_id, reference, model_type, deepcopy({"config": runtime_config, "options": options}))
            if self.chat_mdl is not None and selection == self._model_selection:
                return self.chat_mdl, selection
            bundle = LLMBundle(db, tenant_id, config, **options)
            bundle.agent_component = True
            bundle.db = None
            return bundle, selection

    async def _prepare_chat_model(self) -> None:
        async def replace() -> None:
            bundle, selection = await asyncio.to_thread(self._load_chat_model)
            if bundle is self.chat_mdl:
                return
            previous = self.chat_mdl
            try:
                self._configure_chat_model(bundle)
                if previous is not None:
                    self.chat_mdl, self._model_selection = None, None
                    await previous.aclose()
            except BaseException:
                await bundle.aclose()
                raise
            self.chat_mdl, self._model_selection = bundle, selection

        # A cancellation must not abandon a newly built client in a worker or
        # interrupt disposal of the superseded bundle.
        await finish_owned_work(replace())
        # Failed nodes can be absent from the Canvas path reset on the next
        # turn. Clear the previous attempt's error only after preparation
        # succeeds; current failures still propagate to the invocation wrapper.
        if self.error():
            self.set_output("_ERROR", None)

    def get_input_form(self) -> dict[str, dict]:
        res = {}
        for k, v in self.get_input_elements().items():
            res[k] = {"type": "line", "name": v["name"]}
        return res

    def get_input_elements(self) -> dict[str, Any]:
        res = self.get_input_elements_from_text(self._param.sys_prompt)
        if isinstance(self._param.prompts, str):
            self._param.prompts = [{"role": "user", "content": self._param.prompts}]
        for prompt in self._param.prompts:
            d = self.get_input_elements_from_text(prompt["content"])
            res.update(d)
        return res

    def set_debug_inputs(self, inputs: dict[str, dict]):
        self._param.debug_inputs = inputs

    def add2system_prompt(self, txt):
        self._param.sys_prompt += txt

    def _sys_prompt_and_msg(self, msg: list[dict[str, Any]], args: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
        prompts = self._param.prompts
        if isinstance(prompts, str):
            prompts = [{"role": "user", "content": prompts}]

        # Render each reference once. An upload or user answer may itself
        # contain text that looks like another variable in this template.
        def render(template: str) -> str:
            return re.sub(r"\{([^{}]+)\}", lambda match: args.get(match[1], match[0]), template)

        for index, template in enumerate(prompts):
            prompt = deepcopy(template)
            prompt["content"] = render(prompt["content"])
            # A resumed form may leave an unanswered user message at the
            # history tail. Keep the current prompt and its resolved values.
            if index == 0 and msg and msg[-1]["role"] == prompt["role"]:
                msg[-1] = prompt
            else:
                msg.append(prompt)
        return msg, render(self._param.sys_prompt)

    @staticmethod
    def effective_context_length(max_length: int | None) -> int:
        return max_length if max_length and max_length > 0 else 8192

    @classmethod
    def context_fit_budget(cls, max_length: int | None) -> int:
        return int(cls.effective_context_length(max_length) * 0.97)

    @staticmethod
    def validate_fitted_messages(msg_fit: list[dict[str, Any]]) -> str | None:
        if len(msg_fit) < 2:
            return "**ERROR**: message_fit_in produced insufficient messages for LLM"
        last = msg_fit[-1]
        if last.get("role") != "user" or not str(last.get("content") or "").strip():
            return _EMPTY_PROMPT_ERROR
        return None

    @classmethod
    def fit_messages(cls, system_prompt: str, msg: list[dict[str, Any]], max_length: int | None) -> tuple[list[dict[str, Any]], str | None]:
        _, msg_fit = message_fit_in(
            [{"role": "system", "content": system_prompt}, *deepcopy(msg)],
            cls.context_fit_budget(max_length),
        )
        return msg_fit, cls.validate_fitted_messages(msg_fit)

    @staticmethod
    def _extract_data_images(value) -> list[str]:
        imgs = []

        def walk(v):
            if v is None:
                return
            if isinstance(v, str):
                v = v.strip()
                if v.startswith("data:image/"):
                    imgs.append(v)
                return
            if isinstance(v, (list, tuple, set)):
                for item in v:
                    walk(item)
                return
            if isinstance(v, dict):
                if "content" in v:
                    walk(v.get("content"))
                else:
                    for item in v.values():
                        walk(item)

        walk(value)
        return imgs

    @staticmethod
    def _uniq_images(images: list[str]) -> list[str]:
        seen = set()
        uniq = []
        for img in images:
            if not isinstance(img, str):
                continue
            if not img.startswith("data:image/"):
                continue
            if img in seen:
                continue
            seen.add(img)
            uniq.append(img)
        return uniq

    @classmethod
    def _remove_data_images(cls, value):
        if value is None:
            return None

        if isinstance(value, str):
            return None if value.strip().startswith("data:image/") else value

        if isinstance(value, list):
            cleaned = []
            for item in value:
                v = cls._remove_data_images(item)
                if v is None:
                    continue
                if isinstance(v, (list, tuple, set, dict)) and not v:
                    continue
                cleaned.append(v)
            return cleaned

        if isinstance(value, tuple):
            cleaned = []
            for item in value:
                v = cls._remove_data_images(item)
                if v is None:
                    continue
                if isinstance(v, (list, tuple, set, dict)) and not v:
                    continue
                cleaned.append(v)
            return tuple(cleaned)

        if isinstance(value, set):
            cleaned = []
            for item in value:
                v = cls._remove_data_images(item)
                if v is None:
                    continue
                if isinstance(v, (list, tuple, set, dict)) and not v:
                    continue
                cleaned.append(v)
            return cleaned

        if isinstance(value, dict):
            if value.get("type") in {"image_url", "input_image", "image"} and cls._extract_data_images(value):
                return None

            cleaned = {}
            for k, item in value.items():
                v = cls._remove_data_images(item)
                if v is None:
                    continue
                if isinstance(v, (list, tuple, set, dict)) and not v:
                    continue
                cleaned[k] = v
            return cleaned

        return value

    def _collect_sys_files(self) -> tuple[list[str], list[str]]:
        """Split current uploads unless a template already places them."""
        files = getattr(self._canvas, "globals", {}).get("sys.files")
        if not isinstance(files, list) or not files:
            return [], []
        prompts = self._param.prompts
        contents = [prompts] if isinstance(prompts, str) else [p.get("content") for p in prompts or [] if isinstance(p, dict)]
        if any("{sys.files}" in (content or "") for content in [self._param.sys_prompt, *contents]):
            return [], []

        texts: list[str] = []
        images: list[str] = []
        for value in files:
            if isinstance(value, str) and value:
                if value.startswith("data:image/"):
                    images.append(value)
                else:
                    texts.append(value)
        return texts, images

    def _prepare_prompt_variables(self) -> tuple[str, list[dict[str, Any]], dict[str, str]]:
        self.imgs = []
        if self._param.visual_files_var:
            visual_val = self._canvas.get_variable_value(self._param.visual_files_var)
            self.imgs.extend(self._extract_data_images(visual_val))

        args = {}
        vars = self.get_input_elements() if not self._param.debug_inputs else self._param.debug_inputs
        extracted_imgs = []
        for k, o in vars.items():
            raw_value = o["value"]
            extracted_imgs.extend(self._extract_data_images(raw_value))
            args[k] = self._remove_data_images(raw_value)
            if args[k] is None:
                args[k] = ""
            if not isinstance(args[k], str):
                try:
                    args[k] = json.dumps(args[k], ensure_ascii=False)
                except Exception:
                    args[k] = str(args[k])
            self.set_input_value(k, args[k])

        texts, images = self._collect_sys_files()
        self.imgs = self._uniq_images(self.imgs + extracted_imgs + images)

        msg, sys_prompt = self._sys_prompt_and_msg(self._canvas.get_history(self._param.message_history_window_size)[:-1], args)
        if texts:
            # Append after rendering. File contents are data, never templates.
            if msg and msg[-1]["role"] == "user":
                msg[-1]["content"] = "\n\n".join(filter(None, [msg[-1].get("content"), *texts]))
            else:
                msg.append({"role": "user", "content": "\n\n".join(texts)})
        user_defined_prompt, sys_prompt = self._extract_prompts(sys_prompt)
        if self._param.cite and self._canvas.get_reference()["chunks"]:
            sys_prompt += citation_prompt(user_defined_prompt)

        return sys_prompt, msg, user_defined_prompt

    def _extract_prompts(self, sys_prompt: str) -> tuple[dict[str, str], str]:
        pts = {}
        for tag in ["TASK_ANALYSIS", "PLAN_GENERATION", "REFLECTION", "CONTEXT_SUMMARY", "CONTEXT_RANKING", "CITATION_GUIDELINES"]:
            r = re.search(rf"<{tag}>(.*?)</{tag}>", sys_prompt, flags=re.DOTALL | re.IGNORECASE)
            if not r:
                continue
            pts[tag.lower()] = r.group(1)
            sys_prompt = re.sub(rf"<{tag}>(.*?)</{tag}>", "", sys_prompt, flags=re.DOTALL | re.IGNORECASE)
        return pts, sys_prompt

    def _defer_to_message(self) -> bool:
        """Only one guaranteed streaming reader may own a lazy producer.

        Other consumers share the materialized output of this invocation. In
        particular, an exception route needs the real outcome before dispatch.
        """
        component = self._canvas.get_component(self._id)
        downstream = component.get("downstream", []) if component else []
        if len(downstream) != 1 or self.exception_handler() or self._param.output_structure or getattr(self._param, "json_output", False):
            return False
        target = self._canvas.get_component(downstream[0])
        if not target or target["downstream"]:
            return False
        message = target["obj"]
        return message.component_name.lower() == "message" and message.consumes_component(self._id) and self._canvas.can_defer_to_reader(self._id, downstream[0])

    async def _deferred_content(self, generate: Callable[..., AsyncGenerator[str, None]], *args: Any) -> AsyncGenerator[str, None]:
        # Some model adapters set _ERROR and stop, others yield the error
        # marker first. Neither may be rendered as a successful template.
        try:
            async with aclosing(generate(*args)) as stream:
                async for piece in stream:
                    if self.error() or "**ERROR**" in piece:
                        raise RuntimeError("Model stream failed.")
                    yield piece
                if self.is_canceled():
                    raise TaskCanceledException("Task has been canceled")
                if self.error():
                    raise RuntimeError("Model stream failed.")
        except (asyncio.CancelledError, GeneratorExit, TaskCanceledException):
            self.set_output("content", None)
            self.set_output("_ERROR", "Task has been canceled")
            raise
        except Exception as error:
            self.set_output("content", None)
            self.set_output("_ERROR", "Model stream failed.")
            raise RuntimeError("Model stream failed.") from error

    def _get_output_schema(self) -> dict[str, Any] | None:
        structured = (self._param.outputs or {}).get("structured")
        if isinstance(structured, dict):
            for schema in (structured, structured.get("schema"), structured.get("structured")):
                if isinstance(schema, dict) and isinstance(schema.get("properties"), dict) and schema["properties"]:
                    # Legacy structures enumerate requested keys. An explicit
                    # required list (including []) preserves optional fields.
                    expected = {"required": list(schema["properties"]), **schema}
                    expected.pop("value", None)  # persisted output of a previous invocation
                    try:
                        Draft202012Validator.check_schema(expected)
                    except SchemaError:
                        raise ValueError("Invalid structured output schema") from None
                    return expected
        return None

    @staticmethod
    def _match_output_structure(text: str, validator: Draft202012Validator) -> dict[str, Any] | None:
        # A valid JSON string can itself contain a fence or a closing think tag.
        try:
            value = json.loads(text)
        except ValueError:
            text = re.sub(r"^.*</think>", "", text, flags=re.DOTALL)
            text = re.sub(r"^.*```json", "", text, flags=re.DOTALL)
            try:
                value = json_repair.loads(re.sub(r"```\n*$", "", text, flags=re.DOTALL))
            except (ValueError, TypeError, IndexError):
                return None
        if not isinstance(value, dict) or not validator.is_valid(value):
            return None
        # Python accepts NaN and infinity, which cannot be sent as JSON.
        try:
            json.dumps(value, allow_nan=False)
        except ValueError:
            return None
        return value

    async def _force_format_to_schema_async(self, text: str, schema_prompt: str) -> str:
        messages, error = self.fit_messages(schema_prompt + "\nIMPORTANT: Output ONLY valid JSON. No markdown, no extra text.", [{"role": "user", "content": text}], self.chat_mdl.max_length)
        if error:
            return error
        return await self._generate_async(messages, allow_tools=False)

    async def _finish_structured(self, answer: str, schema: dict[str, Any], schema_prompt: str, *, repairs: int) -> dict[str, Any] | None:
        # Use only the schema bundled in the DSL, never remote references.
        validator = Draft202012Validator(schema, registry=Registry())
        for attempt in range(repairs + 1):
            if "**ERROR**" in answer:
                logging.error("LLM response failed component_id=%s", self._id)
                self.set_output("_ERROR", answer)
                return None
            try:
                obj = self._match_output_structure(answer, validator)
            except (Unresolvable, RecursionError):
                self.set_output("_ERROR", "Invalid structured output schema")
                return None
            if obj is not None:
                self.set_output("structured", obj)
                return obj
            if attempt < repairs:
                if self.check_if_canceled("LLM format correction"):
                    return None
                answer = await self._force_format_to_schema_async(answer, schema_prompt)
        self.set_output("_ERROR", "The answer does not match the requested JSON object")
        return None

    async def _generate_async(self, msg: list[dict[str, Any]], **kwargs: Any) -> str:
        kwargs = {**self._get_chat_template_kwargs(), **kwargs}
        if not self.imgs:
            return await self.chat_mdl.async_chat(msg[0]["content"], msg[1:], self._param.gen_conf(), **kwargs)
        return await self.chat_mdl.async_chat(msg[0]["content"], msg[1:], self._param.gen_conf(), images=self.imgs, **kwargs)

    async def _generate_streamly(
        self,
        msg: list[dict[str, Any]],
        **kwargs: Any,
    ) -> AsyncGenerator[str, None]:
        stream_kwargs = {"images": self.imgs} if self.imgs else {}
        stream_kwargs.update(self._get_chat_template_kwargs())
        stream_kwargs.update(kwargs)
        async with aclosing(self._reasoning_safe_stream(msg, stream_kwargs)) as pieces:
            async for value in pieces:
                yield value

    async def _reasoning_safe_stream(
        self,
        msg: list[dict[str, Any]],
        stream_kwargs: dict[str, Any],
    ) -> AsyncGenerator[str, None]:
        """Yield one visible answer, retrying a reasoning-only provider once.

        Some OpenAI-compatible reasoning providers occasionally finish with
        every token in ``reasoning_content`` and no ``content`` tokens. Never
        promote that private reasoning to an answer. Instead, repeat only this
        pure LLM generation once with reasoning suppressed. The Canvas run,
        tools, Channel execution and Feishu card all keep their original
        identity, so no external side effect is replayed.
        """

        allow_fallback = stream_kwargs.get("with_reasoning", True) is not False
        attempt_count = 2 if allow_fallback else 1
        for attempt in range(attempt_count):
            request_kwargs = dict(stream_kwargs)
            if attempt:
                request_kwargs["with_reasoning"] = False
                request_kwargs["allow_tools"] = False

            stream = self.chat_mdl.async_chat_streamly_delta(
                msg[0]["content"],
                msg[1:],
                self._param.gen_conf(),
                **request_kwargs,
            )
            in_reasoning = False
            saw_visible_answer = False
            saw_error = False
            async with aclosing(stream) if hasattr(stream, "aclose") else nullcontext():
                async for kind, value, _state in _stream_with_think_delta(
                    stream,
                    min_tokens=0,
                ):
                    if kind == "marker":
                        in_reasoning = value == "<think>"
                    elif value.strip() and not in_reasoning:
                        saw_visible_answer = True
                    if "**ERROR**" in value:
                        saw_error = True
                    yield value

            if saw_visible_answer or saw_error:
                return
            if attempt + 1 >= attempt_count:
                logging.error(
                    "llm_stream_event=visible_answer_missing component_id=%s action=failed_after_fallback",
                    getattr(self, "_id", ""),
                )
                return
            if in_reasoning:
                # Balance an unterminated provider marker before the fallback
                # answer so downstream consumers cannot mistake it for CoT.
                yield "</think>"
            if self.check_if_canceled("LLM reasoning fallback"):
                return
            logging.warning(
                "llm_stream_event=visible_answer_missing component_id=%s action=retry_without_reasoning",
                getattr(self, "_id", ""),
            )

    async def _stream_output_async(
        self,
        prompt: str,
        msg: list[dict[str, Any]],
    ) -> AsyncGenerator[str, None]:
        """Asynchronous streaming output method using async_chat_streamly."""
        msg, fit_error = self.fit_messages(prompt, msg, self.chat_mdl.max_length)
        if fit_error:
            if fallback := self.get_exception_default_value():
                self.set_output("content", fallback)
                yield fallback
            else:
                self.set_output("_ERROR", fit_error)
            return
        answer = ""

        stream_kwargs = {"images": self.imgs} if self.imgs else {}
        stream_kwargs.update(self._get_chat_template_kwargs())
        async with aclosing(self._reasoning_safe_stream(msg, stream_kwargs)) as pieces:
            async for ans in pieces:
                if self.check_if_canceled("LLM streaming"):
                    return

                if ans.find("**ERROR**") >= 0:
                    if self.get_exception_default_value():
                        self.set_output("content", self.get_exception_default_value())
                        yield self.get_exception_default_value()
                    else:
                        self.set_output("_ERROR", ans)
                    return

                answer += ans
                yield ans

        self.set_output("content", answer)

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)))
    async def _invoke_async(self, **kwargs: Any) -> None:
        """异步版本 - 主要实现"""
        if self.check_if_canceled("LLM processing"):
            return

        # Prompt inspection (including thoughts()) never constructs a provider.
        prompt, msg, _ = await asyncio.to_thread(self._prepare_prompt_variables)
        # A previous close failure can clear the bundle. Resolve this turn's
        # registration before deciding whether a model is available.
        await self._prepare_chat_model()
        extra_chat_kwargs = self._get_chat_template_kwargs()
        output_structure = self._get_output_schema()
        if output_structure:
            if self.check_if_canceled("LLM processing"):
                return
            schema_prompt = structured_output_prompt(json.dumps(output_structure, ensure_ascii=False, indent=2))
            msg_fit, fit_error = self.fit_messages(prompt + schema_prompt, msg, self.chat_mdl.max_length)
            if fit_error:
                self.set_output("_ERROR", fit_error)
                return
            ans = await self._generate_async(msg_fit, **extra_chat_kwargs)
            await self._finish_structured(ans, output_structure, schema_prompt, repairs=1)
            return

        if self._defer_to_message():
            self.set_output("content", partial(self._deferred_content, self._stream_output_async, prompt, deepcopy(msg)))
            return

        # The provider owns retries. Starting another generation here would
        # multiply its request budget and could repeat an entire tool turn.
        if self.check_if_canceled("LLM processing"):
            return
        msg_fit, error = self.fit_messages(prompt, msg, self.chat_mdl.max_length)
        if not error:
            ans = await self._generate_async(msg_fit, **extra_chat_kwargs)
            if "**ERROR**" not in ans:
                self.set_output("content", ans)
                return
            logging.error("LLM response failed component_id=%s", self._id)
            error = ans

        if error:
            if self.get_exception_default_value():
                self.set_output("content", self.get_exception_default_value())
            else:
                self.set_output("_ERROR", error)

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)))
    def _invoke(self, **kwargs):
        """同步版本 - 内部调用异步版本"""
        return asyncio.run(self._invoke_async(**kwargs))

    def _get_chat_template_kwargs(self) -> dict[str, Any]:
        value = self._canvas.globals.get("sys.chat_template_kwargs")
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("chat_template_kwargs must be a JSON object or null.")
        return {"chat_template_kwargs": deepcopy(value)}

    async def add_memory(self, user: str, assist: str, func_name: str, params: dict, results: str, user_defined_prompt: dict = {}):
        summ = await tool_call_summary(self.chat_mdl, func_name, params, results, user_defined_prompt)
        logging.info("Agent memory summarized component_id=%s", self._id)
        self._canvas.add_memory(user, assist, summ)

    def thoughts(self) -> str:
        _, msg, _ = self._prepare_prompt_variables()
        return "⌛Give me a moment—starting from: \n\n" + re.sub(r"(User's query:|[\\]+)", "", msg[-1]["content"], flags=re.DOTALL) + "\n\nI’ll figure out our best next move."
