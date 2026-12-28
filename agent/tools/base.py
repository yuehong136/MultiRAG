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
import re
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from timeit import default_timer as timer
from typing import Any, NotRequired, TypedDict

from agent.component.base import ComponentBase, ComponentParamBase
from common.exceptions import TaskCanceledException, ToolError, UnknownToolOutcome, tool_failure_text
from common.mcp_tool_call_conn import MCP_TOOL_CALL_TIMEOUT, MCPToolBinding, MCPToolCallSession, ToolCallSession, mcp_call_outcome
from common.misc_utils import get_uuid, hash_str2int, thread_pool_exec
from common.token_utils import num_tokens_from_string
from core.prompts.generator import kb_prompt

# A tool's arguments and its error are shown to whoever builds the Agent, cut to what a row can show.
# 2 KB is what upstream RAGFlow's chat stream gives a tool's arguments.
_ARGS_LIMIT = 2048
_ERROR_LIMIT = 500
_REFERENCE_TOKEN_BUDGET = 200_000
# These search providers count complete reference blocks, including titles
# and URLs. The remaining tools use the content-only budget of kb_prompt.
_COMPLETE_REFERENCE_TOOLS = frozenset({"BGPT", "Google", "GoogleScholar", "SearXNG", "Wikipedia"})
# The ``error_code`` of a failure no tool author wrote a message for.
INTERNAL_ERROR = "internal_error"
# The ``error_code`` of an MCP tool call its server answered with an error, or could not be reached for.
MCP_ERROR = "mcp_error"


@dataclass
class ToolCall:
    """One call of a tool, as the run's ``tool_call`` and ``tool_result`` events describe it.

    The tool being called reads its call with ``current_tool_call`` and says what the call made or how it
    failed; the events carry that. LangGraph hands a tool its stream writer the same way, through the context.
    """

    call_id: str
    files: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    # Only the in-process callback can read this value, never a public Canvas event.
    mcp_result: Any = field(default=None, repr=False)

    def fail(self, error: BaseException) -> None:
        """Record why the call failed, for whoever builds the Agent: the model reads ``tool_failure_text`` instead."""
        expected = isinstance(error, ToolError)
        self.error = self.error or (str(error) if expected else f"{type(error).__name__}: {error}")
        self.error_code = self.error_code or (error.code if expected else INTERNAL_ERROR)


_CURRENT_CALL: ContextVar[ToolCall | None] = ContextVar("agent_tool_call", default=None)


def current_tool_call() -> ToolCall | None:
    """The call a tool is serving, or None when it is not called through an Agent's tool session."""
    return _CURRENT_CALL.get()


class ToolParameter(TypedDict):
    type: str
    description: str
    displayDescription: NotRequired[str]
    enum: NotRequired[list[str]]
    items: NotRequired[dict[str, Any]]
    default: NotRequired[Any]
    required: bool


class ToolMeta(TypedDict):
    name: str
    displayName: str
    description: str
    displayDescription: str
    parameters: dict[str, ToolParameter]


class LLMToolPluginCallSession(ToolCallSession):
    def __init__(
        self,
        tools_map: dict[str, object],
        callback: partial,
        emit: Callable[[str, dict[str, Any]], None] | None = None,
        redact: Callable[[Any], Any] | None = None,
        component_id: str = "",
    ):
        self.tools_map = tools_map
        self.callback = callback
        # Where a call's start and its outcome go while the run streams; without it the session is silent.
        self.emit = emit
        self.redact = redact
        self.component_id = component_id

    def _emit_call(self, call: ToolCall, name: str, tool_obj: object, arguments: Mapping[str, Any]) -> None:
        """Say that a tool is running, when it starts: ``tool_call`` with ``status`` running, as upstream's chat stream."""
        if self.emit is None:
            return
        data: dict[str, Any] = {"call_id": call.call_id, "component_id": self.component_id, "tool": name, "tool_type": _tool_type(tool_obj), "status": "running"}
        try:
            args = self.redact(dict(arguments)) if self.redact else dict(arguments)
            text = json.dumps(args, ensure_ascii=False, default=str)
            if len(text) > _ARGS_LIMIT:
                data.update(args=text[:_ARGS_LIMIT], args_truncated=True)
            else:
                data["args"] = json.loads(text)
            expected_output = getattr(tool_obj, "expected_output", None)
            if callable(expected_output) and (expected := expected_output(**arguments)):
                data["expected_output"] = expected
        except Exception:
            # What a row shows of a call must never decide whether the call runs.
            logging.warning("[ToolCall] could not describe call call_id=%s", call.call_id)
        self.emit("tool_call", data)

    def _emit_result(self, call: ToolCall, name: str, tool_obj: object, elapsed: float) -> None:
        """Say how the call ended: ``tool_result`` under the same ``call_id``, the outcome without the result itself."""
        if self.emit is None:
            return
        error = call.error
        failed = bool(error or call.error_code)
        data: dict[str, Any] = {
            "call_id": call.call_id,
            "component_id": self.component_id,
            "tool": name,
            "tool_type": _tool_type(tool_obj),
            "status": "failed" if failed else "completed",
            "duration_ms": int(elapsed * 1000),
        }
        if error:
            data["error"] = error[:_ERROR_LIMIT]
        if call.error_code:
            data["error_code"] = call.error_code
        if call.files:
            data["files"] = [dict(file) for file in call.files]
        self.emit("tool_result", data)

    def tool_call(self, name: str, arguments: dict[str, Any]) -> Any:
        """
        同步工具调用方法 - 内部调用异步版本。
        """
        return asyncio.run(self.tool_call_async(name, arguments))

    async def tool_call_async(self, name: str, arguments: dict[str, Any]) -> Any:
        """
        异步工具调用方法 - 主要实现。

        用于纯异步上下文（如 FastAPI async 端点），避免在已运行的事件循环中调用 asyncio.run()。
        """
        if name not in self.tools_map:
            raise ToolError(f"Tool {name} does not exist", code="unknown_tool")
        if not isinstance(arguments, Mapping):
            raise ToolError(f"Tool arguments for {name} must be an object, got {type(arguments).__name__}", code="invalid_arguments")
        st = timer()
        tool_obj = self.tools_map[name]
        call = ToolCall(get_uuid())
        logging.info("[ToolCall] invoke call_id=%s", call.call_id)
        token = _CURRENT_CALL.set(call)
        try:
            visible = tool_obj.trace_arguments(arguments) if isinstance(tool_obj, ToolBase) else arguments
            self._emit_call(call, name, tool_obj, visible)
            resp = await self._dispatch(name, tool_obj, arguments)
        except Exception as error:
            # The caller turns what is raised here into the model's text with ``tool_failure_text``.
            call.fail(error)
            self._emit_result(call, name, tool_obj, timer() - st)
            raise
        else:
            elapsed = timer() - st
            logging.info("[ToolCall] done call_id=%s elapsed=%.2fs failed=%s", call.call_id, elapsed, bool(call.error or call.error_code))
            # Correlate the private result with its start before clearing the call context.
            try:
                self.callback(name, visible, resp, elapsed_time=elapsed)
            finally:
                self._emit_result(call, name, tool_obj, elapsed)
            return resp
        finally:
            _CURRENT_CALL.reset(token)

    @staticmethod
    async def _call_mcp(session: Any, name: str, arguments: Mapping[str, Any]) -> Any:
        """Call an MCP tool; what its server says of a failure is for the model, and the call counts as failed."""
        with mcp_call_outcome(include_result=True) as outcome:
            resp = await thread_pool_exec(session.tool_call, name, arguments, MCP_TOOL_CALL_TIMEOUT)
        if (call := current_tool_call()) is not None:
            if outcome.get("is_error"):
                call.error = call.error or str(outcome.get("error") or resp)
                call.error_code = call.error_code or MCP_ERROR
            elif isinstance(resp, UnknownToolOutcome):
                call.error_code = call.error_code or MCP_ERROR
            else:
                call.mcp_result = outcome.get("result")
        return resp

    async def _dispatch(self, name: str, tool_obj: Any, arguments: Mapping[str, Any]) -> Any:
        if isinstance(tool_obj, MCPToolBinding):
            # The alias selected by the model is never used as authorization
            # or wire authority. Dispatch only the server canonical name.
            resp = await self._call_mcp(tool_obj.session, tool_obj.original_name, arguments)
            recent_logs = getattr(tool_obj.session, "_recent_logs", None)
            if recent_logs:
                self.callback(f"{name}:mcp_logs", {}, "\n".join(recent_logs))
        elif isinstance(tool_obj, MCPToolCallSession):
            # MCP 调用仍然是同步的，需要放到线程中
            resp = await self._call_mcp(tool_obj, name, arguments)
            # Phase 4: 将 MCP 服务端日志/进度通过 callback 上报前端
            # 兼容性：无日志时 _recent_logs 为空列表，自动跳过
            recent_logs = getattr(tool_obj, "_recent_logs", None)
            if recent_logs:
                self.callback(f"{name}:mcp_logs", {}, "\n".join(recent_logs))
        else:
            if hasattr(tool_obj, "invoke_async") and asyncio.iscoroutinefunction(tool_obj.invoke_async):
                resp = await tool_obj.invoke_async(**arguments)
            else:
                resp = await thread_pool_exec(tool_obj.invoke, **arguments)

            if resp is None:
                output = getattr(tool_obj, "output", None)
                if callable(output):
                    fallback_output = output()
                    if isinstance(fallback_output, dict) and fallback_output.get("content") not in (None, ""):
                        resp = fallback_output["content"]
                    else:
                        resp = fallback_output
                    logging.warning("[ToolCall] void invoke, using component output")
        return resp

    def get_tool_obj(self, name):
        return self.tools_map[name]


class ToolParamBase(ComponentParamBase):
    def __init__(self):
        # self.meta:ToolMeta = None
        super().__init__()
        self._init_inputs()
        self._init_attr_by_meta()

    def _init_inputs(self):
        self.inputs = {}
        for k, p in self.meta["parameters"].items():
            self.inputs[k] = deepcopy(p)

    def _init_attr_by_meta(self):
        for k, p in self.meta["parameters"].items():
            if not hasattr(self, k):
                setattr(self, k, p.get("default"))

    def get_meta(self):
        params = {}
        for k, p in self.meta["parameters"].items():
            params[k] = {"type": p["type"], "description": p["description"]}
            if "enum" in p:
                params[k]["enum"] = p["enum"]
            if "items" in p:
                # An array schema without its item type is refused by OpenAI and Gemini.
                params[k]["items"] = p["items"]

        desc = getattr(self, "description", None) or self.meta["description"]
        function_name = getattr(self, "function_name", self.meta["name"])

        return {
            "type": "function",
            "function": {
                "name": function_name,
                "description": desc,
                "parameters": {"type": "object", "properties": params, "required": [k for k, p in self.meta["parameters"].items() if p["required"]]},
            },
        }


def _tool_type(tool_obj: object) -> str:
    """What kind of tool a call went to: the component's name, which a client has a label and an icon for."""
    if isinstance(tool_obj, MCPToolBinding | MCPToolCallSession):
        return "MCP"
    return str(getattr(tool_obj, "component_name", "") or type(tool_obj).__name__)


class ToolBase(ComponentBase):
    def __init__(self, canvas, id, param: ComponentParamBase):
        from agent.canvas import Canvas  # Local import to avoid cyclic dependency

        assert isinstance(canvas, Canvas), "canvas must be an instance of Canvas"
        self._canvas = canvas
        self._id = id
        self._param = param
        self._param.check()

    def get_meta(self) -> dict[str, Any]:
        return self._param.get_meta()

    def trace_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Select what the live event and persisted tool call may show, independently of dispatch."""
        return arguments

    def _failed(self, error: Exception) -> str:
        """Record that the run raised, and return what its caller reads of it.

        Called by a model, the tool answers with ``tool_failure_text``: a ``ToolError``'s own message, or the
        fixed sentence for anything its author did not expect. Run as a node of the canvas, the error is the
        node's, as before.
        """
        call = current_tool_call()
        if call is None:
            logging.error("[ToolCall] node failed tool=%s kind=%s", self.component_name, type(error).__name__)
            # Agent has a public error output distinct from its in-process cause.
            self.set_output("_ERROR", str(error))
            return str(error)
        if isinstance(error, TaskCanceledException):
            raise error
        call.fail(error)
        if isinstance(error, ToolError):
            logging.info("[ToolCall] failed call_id=%s tool=%s code=%s", call.call_id, self.component_name, error.code)
        else:
            logging.error("[ToolCall] failed call_id=%s tool=%s kind=%s", call.call_id, self.component_name, type(error).__name__)
            return UnknownToolOutcome(tool_failure_text(error))
        return tool_failure_text(error)

    def invoke(self, **kwargs):
        if self.check_if_canceled("Tool processing"):
            return

        self.set_output("_created_time", time.perf_counter())
        try:
            res = self._invoke(**kwargs)
        except Exception as e:
            res = self._failed(e)
        self._param.debug_inputs = []

        self.set_output("_elapsed_time", time.perf_counter() - self.output("_created_time"))
        return res

    async def invoke_async(self, **kwargs):
        """
        Async wrapper for tool invocation.
        If `_invoke` is a coroutine, await it directly; otherwise run in a thread to avoid blocking.
        Mirrors the exception handling of `invoke`.
        """
        if self.check_if_canceled("Tool processing"):
            return

        self.set_output("_created_time", time.perf_counter())
        try:
            fn_async = getattr(self, "_invoke_async", None)
            if fn_async and asyncio.iscoroutinefunction(fn_async):
                res = await fn_async(**kwargs)
            elif asyncio.iscoroutinefunction(self._invoke):
                res = await self._invoke(**kwargs)
            else:
                res = await thread_pool_exec(self._invoke, **kwargs)
        except Exception as e:
            res = self._failed(e)
        self._param.debug_inputs = []

        self.set_output("_elapsed_time", time.perf_counter() - self.output("_created_time"))
        return res

    def _retrieve_chunks(
        self,
        res_list: list[Any],
        get_title: Callable[[Any], Any],
        get_url: Callable[[Any], Any],
        get_content: Callable[[Any], str | None],
        get_score: Callable[[Any], float] | None = None,
    ) -> None:
        chunks = []
        aggs = []
        for r in res_list:
            content = get_content(r)
            if not content:
                continue
            content = re.sub(r"!?\[[a-z]+\]\(data:image/png;base64,[ 0-9A-Za-z/_=+-]+\)", "", content)
            content = content[:10000]
            if not content:
                continue
            id = str(hash_str2int(content))
            title = get_title(r)
            url = get_url(r)
            score = get_score(r) if get_score else 1
            chunks.append({"chunk_id": id, "content": content, "doc_id": id, "docnm_kwd": title, "similarity": score, "url": url})
            aggs.append({"doc_name": title, "doc_id": id, "count": 1, "url": url})
        self._canvas.add_reference(chunks, aggs)
        blocks = kb_prompt({"chunks": chunks, "doc_aggs": aggs}, _REFERENCE_TOKEN_BUDGET, True)
        if self.component_name in _COMPLETE_REFERENCE_TOOLS:
            used = 0
            for index, block in enumerate(blocks):
                used += num_tokens_from_string(block)
                if used > _REFERENCE_TOKEN_BUDGET * 0.97:
                    blocks = blocks[:index]
                    break
        self.set_output("formalized_content", "\n".join(blocks))

    def thoughts(self) -> str:
        return self._canvas.get_component_name(self._id) + " is running..."
