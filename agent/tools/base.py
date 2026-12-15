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
import logging
import re
import time
from collections.abc import Mapping
from copy import deepcopy
from functools import partial
from timeit import default_timer as timer
from typing import Any, TypedDict

from agent.component.base import ComponentBase, ComponentParamBase
from common.mcp_tool_call_conn import MCP_TOOL_CALL_TIMEOUT, MCPToolBinding, MCPToolCallSession, ToolCallSession
from common.misc_utils import hash_str2int, thread_pool_exec
from core.prompts.generator import kb_prompt


class ToolParameter(TypedDict):
    type: str
    description: str
    displayDescription: str
    enum: list[str]
    required: bool


class ToolMeta(TypedDict):
    name: str
    displayName: str
    description: str
    displayDescription: str
    parameters: dict[str, ToolParameter]


class LLMToolPluginCallSession(ToolCallSession):
    def __init__(self, tools_map: dict[str, object], callback: partial):
        self.tools_map = tools_map
        self.callback = callback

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
        assert name in self.tools_map, f"LLM tool {name} does not exist"
        if not isinstance(arguments, Mapping):
            raise TypeError(f"Tool arguments for {name} must be an object, got {type(arguments).__name__}")
        logging.info("[ToolCall] invoke name=%s", name)
        st = timer()
        tool_obj = self.tools_map[name]
        if isinstance(tool_obj, MCPToolBinding):
            # The alias selected by the model is never used as authorization
            # or wire authority. Dispatch only the server canonical name.
            resp = await thread_pool_exec(
                tool_obj.session.tool_call,
                tool_obj.original_name,
                arguments,
                MCP_TOOL_CALL_TIMEOUT,
            )
            recent_logs = getattr(tool_obj.session, "_recent_logs", None)
            if recent_logs:
                self.callback(f"{name}:mcp_logs", {}, "\n".join(recent_logs))
        elif isinstance(tool_obj, MCPToolCallSession):
            # MCP 调用仍然是同步的，需要放到线程中
            resp = await thread_pool_exec(tool_obj.tool_call, name, arguments, MCP_TOOL_CALL_TIMEOUT)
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
                    logging.warning("[ToolCall] void invoke, using component output name=%s", name)

        elapsed = timer() - st
        logging.info(f"[ToolCall] done name={name} elapsed={elapsed:.2f}s result={str(resp)[:200]}")
        self.callback(name, arguments, resp, elapsed_time=elapsed)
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

    def invoke(self, **kwargs):
        if self.check_if_canceled("Tool processing"):
            return

        self.set_output("_created_time", time.perf_counter())
        try:
            res = self._invoke(**kwargs)
        except Exception as e:
            self._param.outputs["_ERROR"] = {"value": str(e)}
            logging.exception(e)
            res = str(e)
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
            self._param.outputs["_ERROR"] = {"value": str(e)}
            logging.exception(e)
            res = str(e)
        self._param.debug_inputs = []

        self.set_output("_elapsed_time", time.perf_counter() - self.output("_created_time"))
        return res

    def _retrieve_chunks(self, res_list: list, get_title, get_url, get_content, get_score=None):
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
        self.set_output("formalized_content", "\n".join(kb_prompt({"chunks": chunks, "doc_aggs": aggs}, 200000, True)))

    def thoughts(self) -> str:
        return self._canvas.get_component_name(self._id) + " is running..."
