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
from collections.abc import AsyncGenerator
from contextlib import aclosing
from copy import deepcopy
from functools import partial
from timeit import default_timer as timer
from typing import Any

from agent.component.llm import LLM, LLMParam
from agent.tools.base import LLMToolPluginCallSession, ToolBase, ToolMeta, ToolParamBase
from agent.tools.image_generation import store_runtime_image
from api.db.db_models import db_connection
from api.db.services.llm_service import LLMBundle
from api.db.services.mcp_server_service import MCPServerService
from api.identity.mcp_delegation.runtime import resolve_mcp_credential_provider
from api.identity.mcp_interactions.runtime import resolve_mcp_interaction_handler
from api.identity.mcp_interactions.tool_gate import maybe_serialize_interaction_tool_calls
from common.connection_utils import timeout
from common.exceptions import ToolError
from common.mcp_tool_call_conn import MCPToolBinding, MCPToolCallSession, mcp_tool_metadata_to_openai_tool
from core.llm.image_generation import image_mime_type
from core.prompts.generator import citation_plus, citation_prompt, full_question, kb_prompt, structured_output_prompt

_logger = logging.getLogger(__name__)


_ORDER_HINT = "This is the order you need to send to the agent."


def _has_order(value: Any) -> bool:
    return isinstance(value, str) and value.strip() not in ("", _ORDER_HINT)


def _child_alias(spec: dict[str, Any], index: int) -> str:
    def text(key: str) -> str:
        value = spec.get(key)
        return value.strip() if isinstance(value, str) else ""

    explicit = text("function_name")
    display = text("name")
    saved = display.replace(" ", "_")
    # Keep the callable names already recorded in a parent's tool history.
    if not explicit and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,53}", saved):
        return f"{saved}_{index}"
    alias = re.sub(r"[^a-zA-Z0-9_-]+", "_", explicit or display or text("id")).strip("_-") or "agent"
    return ("agent_" + alias if alias[0].isdigit() else alias)[:64]


def _unique_child_alias(base: str, used: set[str]) -> str:
    name = base
    count = 1
    while name in used:
        count += 1
        suffix = f"_{count}"
        name = base[: 64 - len(suffix)] + suffix
    return name


class AgentParam(LLMParam, ToolParamBase):
    """
    Define the Agent component parameters.
    """

    def __init__(self):
        self.meta: ToolMeta = {
            "name": "agent",
            "description": "This is an agent for a specific task.",
            "parameters": {
                "user_prompt": {"type": "string", "description": _ORDER_HINT, "default": "", "required": True},
                "reasoning": {
                    "type": "string",
                    "description": ("Supervisor's reasoning for choosing the this agent. Explain why this agent is being invoked and what is expected of it."),
                    "required": True,
                },
                "context": {
                    "type": "string",
                    "description": (
                        "All relevant background information, prior facts, decisions, and state needed by the agent to solve the current query. Should be as detailed and self-contained as possible."
                    ),
                    "required": True,
                },
            },
        }
        super().__init__()
        self.function_name = "agent"
        self.tools = []
        self.mcp = []
        self.max_rounds = 5
        self.description = ""
        self.custom_header = {}

    def check(self) -> None:
        # The editor can store either a single prompt or a chat transcript.
        messages = [{"role": "user", "content": self.prompts}] if isinstance(self.prompts, str) else self.prompts or []
        system = [self.sys_prompt] if self.sys_prompt else []
        prompts = []
        empty_user_prompt = False
        for item in messages:
            if not isinstance(item, dict) or not isinstance(item.get("content"), str):
                raise ValueError("Invalid Agent prompt")
            if item.get("role") == "system":
                system.append(item["content"])
            elif item.get("role") != "user" or _has_order(item["content"]):
                prompts.append(item)
            elif not item["content"].strip():
                empty_user_prompt = True
        if not prompts or prompts[-1].get("role") != "user":
            order = getattr(self, "user_prompt", "")
            # A deliberately blank user prompt after a form means the system
            # text already contains this turn's answer. Missing prompts and
            # the schema hint keep their ordinary query fallback.
            fallback = "\n".join(system) if empty_user_prompt else ""
            if not fallback.strip():
                fallback = order if _has_order(order) else "{sys.query}"
            prompts.append({"role": "user", "content": fallback})
        self.prompts = prompts
        self.sys_prompt = "\n".join(system)
        super().check()


class Agent(LLM, ToolBase):
    component_name = "Agent"
    _child_lock: asyncio.Lock | None = None
    _supervisor_order: str | None = None
    # Images MCP tools returned in this run, kept as runtime files and shown like a tool's own artifacts.
    _mcp_images: tuple[dict[str, Any], ...] = ()

    def __init__(self, canvas: Any, id: str, param: LLMParam) -> None:
        LLM.__init__(self, canvas, id, param)
        self.tools = {}
        loaded = [self._load_tool_obj(spec) for spec in self._param.tools]
        # Reserve all indexed static names first, even when listed after a child.
        reserved = {f"{cpn.get_meta()['function']['name']}_{idx}" for idx, cpn in enumerate(loaded) if not isinstance(cpn, Agent)}
        for idx, (spec, cpn) in enumerate(zip(self._param.tools, loaded, strict=True)):
            if isinstance(cpn, Agent):
                alias = _unique_child_alias(_child_alias(spec, idx), reserved)
                reserved.add(alias)
            else:
                alias = f"{cpn.get_meta()['function']['name']}_{idx}"
            self.tools[alias] = cpn
        self.tool_meta = []
        for indexed_name, tool_obj in self.tools.items():
            original_meta = tool_obj.get_meta()
            indexed_meta = deepcopy(original_meta)
            indexed_meta["function"]["name"] = indexed_name
            self.tool_meta.append(indexed_meta)

        self._mcp_sessions: list[MCPToolCallSession] = []
        reserved_names = set(self.tools)
        interaction_tool_gate_enabled = False
        mcp_name_counts: dict[str, int] = {}
        for mcp in self._param.mcp:
            for canonical_name in mcp["tools"]:
                mcp_name_counts[canonical_name] = mcp_name_counts.get(canonical_name, 0) + 1
        mcp_tool_index = len(self.tools)
        for mcp in self._param.mcp:
            with db_connection() as db:
                mcp_server = MCPServerService.get_by_id(db, mcp["mcp_id"])
            custom_header = self._param.custom_header
            run_context = self._canvas.get_run_context()
            credential_provider = resolve_mcp_credential_provider(
                mcp_server=mcp_server,
                run_context=run_context,
            )
            session_kwargs: dict[str, Any] = {"call_context": run_context}
            if credential_provider is not None:
                session_kwargs["credential_provider"] = credential_provider
                interaction_handler = resolve_mcp_interaction_handler()
                if interaction_handler is not None and credential_provider.supports_interactions:
                    interaction_tool_gate_enabled = True
                    session_kwargs["interaction_handler"] = interaction_handler
                    session_kwargs["tool_output_schemas"] = {
                        tool_name: output_schema
                        for tool_name, tool_meta in mcp["tools"].items()
                        if isinstance(tool_meta, dict)
                        and isinstance(
                            output_schema := tool_meta.get(
                                "outputSchema",
                                tool_meta.get("output_schema"),
                            ),
                            dict,
                        )
                    }
                    session_kwargs["legacy_interaction_tools"] = frozenset(
                        tool_name
                        for tool_name, tool_meta in mcp["tools"].items()
                        if isinstance(tool_meta, dict) and isinstance(tool_meta.get("_meta"), dict) and tool_meta["_meta"].get("com.ofmcp/interaction-mode") == "ask-before-effect"
                    )
            aliases: dict[str, str] = {}
            for tnm, meta in mcp["tools"].items():
                if credential_provider is not None and not credential_provider.is_authorized(tnm):
                    continue
                model_name = tnm
                if mcp_name_counts[tnm] > 1 or model_name in reserved_names:
                    model_name = f"{tnm}_{mcp_tool_index}"
                    while model_name in reserved_names:
                        mcp_tool_index += 1
                        model_name = f"{tnm}_{mcp_tool_index}"
                mcp_tool_index += 1
                self.tool_meta.append(
                    mcp_tool_metadata_to_openai_tool(meta, function_name=model_name),
                )
                reserved_names.add(model_name)
                aliases[model_name] = tnm
            # Validate delegation on construction. Creating live clients waits until
            # the run, so inspecting a DSL or rejecting a request owns no threads.
            open_session = partial(self._open_session, mcp_server, custom_header, session_kwargs, aliases)
            if getattr(canvas, "_loading_components", False) is True:
                canvas._mcp_openers.append(open_session)
            else:
                open_session(self._mcp_sessions)

        for session in self._mcp_sessions:
            if not session.wait_ready(timeout=20):
                logging.warning("MCP session failed to initialize, some tools may not work properly")

        self.callback = partial(self._canvas.tool_use_callback, id)
        # A call is shown under the canvas node that made it, also when a sub-agent of that node makes it.
        toolcall_session = LLMToolPluginCallSession(
            self.tools,
            self.callback,
            emit=self._canvas.emit_run_event,
            redact=self._canvas.redact_sensitive_data,
            component_id=id.split("-->")[0],
        )
        self.toolcall_session = maybe_serialize_interaction_tool_calls(
            toolcall_session,
            enabled=interaction_tool_gate_enabled,
        )
        if self.tool_meta and self.chat_mdl is not None:
            self.chat_mdl.bind_tools(self.toolcall_session, self.tool_meta)

    def _open_session(self, server: Any, headers: Any, options: dict[str, Any], aliases: dict[str, str], sessions: list[MCPToolCallSession]) -> None:
        session = MCPToolCallSession(server, server.variables, headers, **options)
        sessions.append(session)
        session.image_sink = self._keep_mcp_image
        for alias, name in aliases.items():
            self.tools[alias] = MCPToolBinding.from_session(session, name)

    def _bundle_options(self) -> dict[str, Any]:
        return {**super()._bundle_options(), "max_rounds": self._param.max_rounds, "verbose_tool_use": False}

    def _configure_chat_model(self, bundle: LLMBundle) -> None:
        if self.tool_meta:
            bundle.bind_tools(self.toolcall_session, self.tool_meta)

    def _fit_messages(self, prompt: str, msg: list[dict[str, Any]]) -> tuple[list[dict[str, Any]] | None, str | None]:
        fitted, error = self.fit_messages(prompt, msg, self.chat_mdl.max_length)
        if error:
            return None, error
        return fitted, None

    @staticmethod
    def _append_system_prompt(msg: list[dict], extra_prompt: str) -> None:
        if extra_prompt and msg and msg[0]["role"] == "system":
            msg[0]["content"] += "\n" + extra_prompt

    def _load_tool_obj(self, cpn: dict[str, Any]) -> Any:
        from agent.component import component_class

        tool_name = cpn["component_name"]
        is_agent = tool_name.strip().casefold() == "agent"
        if is_agent:
            if self._id.count("-->") >= 8:
                raise ValueError("Agent nesting limit exceeded")
            tool_name = "Agent"
        param = component_class(tool_name + "Param")()
        param.update(cpn["params"])
        if is_agent:
            description = cpn.get("description")
            if isinstance(description, str) and description.strip():
                param.description = description.strip()
            elif not isinstance(param.description, str) or not param.description.strip():
                param.description = ""
        try:
            param.check()
        except Exception as e:
            self.set_output("_ERROR", cpn["component_name"] + f" configuration error: {e}")
            raise
        name = cpn.get("name") or ""
        if is_agent:
            name = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(name)) or "Agent"
        cpn_id = f"{self._id}-->" + name.replace(" ", "_")
        component = component_class(tool_name)(self._canvas, cpn_id, param)
        if is_agent:
            component._child_lock = asyncio.Lock()
        return component

    def get_meta(self) -> dict[str, Any]:
        self._param.function_name = self._id.split("-->")[-1]
        m = super().get_meta()
        if hasattr(self._param, "user_prompt") and self._param.user_prompt:
            m["function"]["parameters"]["properties"]["user_prompt"]["default"] = self._param.user_prompt
        return m

    def get_input_form(self) -> dict[str, dict]:
        res = {}
        for k, v in self.get_input_elements().items():
            res[k] = {"type": "line", "name": v["name"]}
        for cpn in self._param.tools:
            if not isinstance(cpn, LLM):
                continue
            res.update(cpn.get_input_form())
        return res

    def _invoke(self, **kwargs):
        """同步版本 - 内部调用异步版本"""
        return asyncio.run(self._invoke_async(**kwargs))

    async def invoke_async(self, **kwargs: Any) -> Any:
        if self._child_lock is None:
            return await super().invoke_async(**kwargs)
        # Parallel model calls can address the same child. Its model bundle,
        # transient prompt and outputs must stay with one order until it returns.
        async with self._child_lock:
            self.reset(only_output=True)
            return await super().invoke_async(**kwargs)

    def _sys_prompt_and_msg(self, msg: list[dict[str, Any]], args: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
        msg, system = super()._sys_prompt_and_msg(msg, args)
        if self._supervisor_order is not None:
            # Substitute after rendering so model-supplied text is never DSL.
            msg[-1]["content"] = self._supervisor_order
        return msg, system

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 20 * 60)))
    async def _invoke_async(self, **kwargs: Any) -> Any:
        """异步版本 - 主要实现"""
        if self.check_if_canceled("Agent processing"):
            return

        _logger.debug("Agent invocation: inputs=%d tools=%d", len(kwargs), len(self.tools or {}))
        if self._child_lock is not None and (
            not _has_order(kwargs.get("user_prompt")) or any(key not in {"reasoning", "context", "user_prompt"} or not isinstance(value, str) for key, value in kwargs.items())
        ):
            raise ToolError("invalid child Agent order", code="invalid_arguments")
        previous = self._param.prompts
        try:
            result = await self._run_agent(**kwargs)
            if self._child_lock is None:
                return result
            if self.output("_ERROR"):
                raise RuntimeError("Child Agent request failed")
            return result if result is not None else self.output("content")
        finally:
            self._supervisor_order = None
            # A supervisor's order belongs only to this invocation.
            self._param.prompts = previous

    async def _run_agent(self, **kwargs: Any) -> Any:
        if _has_order(kwargs.get("user_prompt")):
            usr_pmt = ""
            if kwargs.get("reasoning"):
                usr_pmt += "\nREASONING:\n{}\n".format(kwargs["reasoning"])
            if kwargs.get("context"):
                usr_pmt += "\nCONTEXT:\n{}\n".format(kwargs["context"])
            if usr_pmt:
                usr_pmt += "\nQUERY:\n{}\n".format(str(kwargs["user_prompt"]))
            else:
                usr_pmt = str(kwargs["user_prompt"])
            _logger.debug("Prepared prompt: characters=%d reasoning=%s context=%s", len(usr_pmt), bool(kwargs.get("reasoning")), bool(kwargs.get("context")))
            self._supervisor_order = usr_pmt
            self._param.prompts = [{"role": "user", "content": ""}]

        if not self.tools:
            if self.check_if_canceled("Agent processing"):
                return
            _logger.debug("Delegating to LLM without tools")
            return await LLM._invoke_async(self, **kwargs)

        prompt, msg, user_defined_prompt = await asyncio.to_thread(self._prepare_prompt_variables)
        prompt = await self._with_tool_context(prompt)
        await self._prepare_chat_model()
        if not self.chat_mdl.is_tools:
            # The model is not given the tools and answers without them. Say so where the Agent's builder is
            # looking instead of only in the server log: the shape is the AI SDK's call warning.
            self._canvas.emit_run_event("node_warning", {"component_id": self._id.split("-->")[0], "type": "unsupported", "feature": "tools", "model": self.chat_mdl.llm_name})
        output_schema = self._get_output_schema()
        schema_prompt = ""
        if output_schema:
            schema = json.dumps(output_schema, ensure_ascii=False, indent=2)
            schema_prompt = structured_output_prompt(schema)

        if not output_schema and self._defer_to_message():
            _logger.debug("Streaming agent output to downstream message")
            self.set_output("content", partial(self._deferred_content, self.stream_output_with_tools_async, prompt, deepcopy(msg), user_defined_prompt))
            return

        fitted, fit_error = self._fit_messages(prompt, msg)
        if fitted is None:
            if fallback := self.get_exception_default_value():
                self.set_output("content", fallback)
            else:
                self.set_output("_ERROR", fit_error)
            return
        msg = fitted
        self._append_system_prompt(msg, schema_prompt)
        _logger.debug("Calling agent model: messages=%d schema=%s", len(msg), bool(schema_prompt))
        # It needs the assignments of this package, which is still being imported here.
        from agent.model_turns import recorder_for

        turns = recorder_for(self._canvas, self._id, self.tools, self.chat_mdl)
        ans = await self._generate_async(msg, **({"turns": turns} if turns is not None else {}))

        if ans.find("**ERROR**") >= 0:
            _logger.error("Agent model returned an error")
            if self.get_exception_default_value():
                self.set_output("content", self.get_exception_default_value())
            else:
                self.set_output("_ERROR", ans)
            return

        if output_schema:
            return await self._finish_structured(ans, output_schema, schema_prompt, repairs=self._param.max_retries + 1)

        artifact_md = self._collect_tool_artifact_markdown(existing_text=ans)
        if artifact_md:
            ans += "\n\n" + artifact_md
        _logger.debug("Agent output: characters=%d artifacts=%s", len(ans), bool(artifact_md))
        self.set_output("content", ans)
        return ans

    async def stream_output_with_tools_async(self, prompt: str, msg: list[dict[str, Any]], user_defined_prompt: dict[str, Any] = {}) -> AsyncGenerator[str, None]:
        if len(msg) > 3:
            st = timer()
            user_request = await full_question(messages=msg, chat_mdl=self.chat_mdl)
            self.callback("Multi-turn conversation optimization", {}, user_request, elapsed_time=timer() - st)
            msg = [*msg[:-1], {"role": "user", "content": user_request}]

        fitted, fit_error = self._fit_messages(prompt, msg)
        if fitted is None:
            fallback = self.get_exception_default_value()
            if not fallback:
                self.set_output("_ERROR", fit_error)
            answer = fallback or str(self.output("_ERROR") or "Invalid prompt")
            self.set_output("content", answer)
            yield answer
            return
        msg = fitted

        need2cite = self._param.cite and self._canvas.get_reference()["chunks"] and self._id.find("-->") < 0
        cited = False
        if need2cite and len(msg) < 7:
            self._append_system_prompt(msg, citation_prompt())
            cited = True

        answer = ""
        async with aclosing(self._generate_streamly(msg)) as pieces:
            async for delta in pieces:
                if self.check_if_canceled("Agent streaming"):
                    return
                if delta.find("**ERROR**") >= 0:
                    fallback = self.get_exception_default_value()
                    if fallback:
                        self.set_output("content", fallback)
                        yield fallback
                    else:
                        self.set_output("_ERROR", delta)
                        self.set_output("content", delta)
                        yield delta
                    return
                if not need2cite or cited:
                    yield delta
                answer += delta

        if not need2cite or cited:
            artifact_md = self._collect_tool_artifact_markdown(existing_text=answer)
            if artifact_md:
                yield "\n\n" + artifact_md
                answer += "\n\n" + artifact_md
            self.set_output("content", answer)
            return

        st = timer()
        cited_answer = ""
        async with aclosing(self._gen_citations_async(answer)) as pieces:
            async for delta in pieces:
                if self.check_if_canceled("Agent streaming"):
                    return
                yield delta
                cited_answer += delta
        artifact_md = self._collect_tool_artifact_markdown(existing_text=cited_answer)
        if artifact_md:
            yield "\n\n" + artifact_md
            cited_answer += "\n\n" + artifact_md
        self.callback("gen_citations", {}, cited_answer, elapsed_time=timer() - st)
        self.set_output("content", cited_answer)

    async def _gen_citations_async(self, text: str) -> AsyncGenerator[str, None]:
        retrievals = self._canvas.get_reference()
        retrievals = {"chunks": list(retrievals["chunks"].values()), "doc_aggs": list(retrievals["doc_aggs"].values())}
        formated_refer = kb_prompt(retrievals, self.effective_context_length(self.chat_mdl.max_length), True)
        messages = [{"role": "system", "content": citation_plus("\n\n".join(formated_refer))}, {"role": "user", "content": text}]
        async with aclosing(self._generate_streamly(messages, allow_tools=False)) as pieces:
            async for delta_ans in pieces:
                yield delta_ans

    async def _with_tool_context(self, prompt: str) -> str:
        """Add what a tool has to tell the model about this run, as LibreChat's toolContextMap does."""
        notes: list[str] = []
        for tool in self.tools.values():
            tool_context = getattr(tool, "tool_context", None)
            if callable(tool_context) and (note := await tool_context()):
                notes.append(note)
        return "\n\n".join([prompt, *notes]) if notes else prompt

    def _keep_mcp_image(self, data: bytes, mime_type: str) -> str | None:
        """Keep an image an MCP tool returned as a runtime file of the run's user; answer with its file ID."""
        detected = image_mime_type(data)
        if detected is None:
            return None
        made = store_runtime_image(self._canvas.artifact_owner_id, data, detected, f"mcp-image-{len(self._mcp_images) + 1}", self._canvas.run_file_origin())
        self._canvas.keep_run_file(made)
        self._mcp_images = (*self._mcp_images, made)
        return made["id"]

    def _collect_tool_artifact_markdown(self, existing_text: str = "") -> str:
        md_parts = []
        artifact_lists: list[Any] = [self._mcp_images]
        for tool_obj in self.tools.values():
            if not hasattr(tool_obj, "_param") or not hasattr(tool_obj._param, "outputs"):
                continue
            artifacts_meta = tool_obj._param.outputs.get("_ARTIFACTS", {})
            artifacts = artifacts_meta.get("value") if isinstance(artifacts_meta, dict) else None
            if artifacts:
                artifact_lists.append(artifacts)
        seen: set[str] = set()
        for artifacts in artifact_lists:
            if not isinstance(artifacts, (list, tuple)):
                continue
            for art in artifacts:
                if not isinstance(art, dict):
                    continue
                url, name = art.get("url"), art.get("name")
                if not isinstance(name, str) or not name.strip() or not isinstance(url, str) or url in seen or url in existing_text:
                    continue
                if not url.startswith("/") or url.startswith("//") or re.search(r"[\s\\()<>]", url):
                    continue
                seen.add(url)
                label = re.sub(r"([\\\[\]])", r"\\\1", " ".join(name.splitlines()))
                mime = art.get("mime_type")
                image = isinstance(mime, str) and mime.startswith("image/")
                if image or (not mime and url.partition("?")[0].lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))):
                    md_parts.append(f"![{label}]({url})")
                else:
                    md_parts.append(f"[Download {label}]({url})")
        return "\n\n".join(md_parts)

    def reset(self, only_output=False):
        """
        Reset all tools if they have a reset method. This avoids errors for tools like MCPToolCallSession.
        """
        for k in self._param.outputs.keys():
            self._param.outputs[k]["value"] = None
        self._mcp_images = ()

        for k, cpn in self.tools.items():
            if hasattr(cpn, "reset") and callable(cpn.reset):
                cpn.reset()
        if only_output:
            return
        for k in self._param.inputs.keys():
            self._param.inputs[k]["value"] = None
        self._param.debug_inputs = {}
