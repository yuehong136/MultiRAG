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
import os
import re
from abc import ABC
from collections.abc import Iterator
from typing import Any

from jinja2.sandbox import SandboxedEnvironment

_jinja2_sandbox = SandboxedEnvironment()
from agent.component.base import ComponentParamBase
from common.connection_utils import timeout

from .message import Message


class StringTransformParam(ComponentParamBase):
    """
    Define the code sandbox component parameters.
    """

    def __init__(self):
        super().__init__()
        self.method = "split"
        self.script = ""
        self.split_ref = ""
        self.delimiters = [","]
        self.outputs = {"result": {"value": "", "type": "string"}}

    def check(self):
        self.check_valid_value(self.method, "Support method", ["split", "merge"])
        self.check_empty(self.delimiters, "delimiters")


class StringTransform(Message, ABC):
    component_name = "StringTransform"

    def iter_variable_references(self) -> Iterator[str]:
        if self._param.method == "split":
            if self._param.split_ref:
                yield self._param.split_ref
        else:
            for _, ref in self._iter_input_references(self._param.script):
                yield ref

    def get_input_elements(self) -> dict[str, Any]:
        if self._param.method == "split":
            return {}
        return self.get_input_elements_from_text(self._param.script)

    def get_input_form(self) -> dict[str, dict]:
        if self._param.method == "split":
            return {"line": {"name": "String", "type": "line"}}
        return self._reference_input_form((match.group(1) or match.group(2), ref) for match, ref in self._iter_input_references(self._param.script))

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)), attempts=1)
    async def _invoke_async(self, **kwargs: Any) -> None:
        if self.check_if_canceled("StringTransform processing"):
            return

        if self._param.method == "split":
            await asyncio.to_thread(self._split, kwargs.get("line"))
        else:
            await self._merge(kwargs)

    def _split(self, line: str | None = None) -> None:
        if self.check_if_canceled("StringTransform split processing"):
            return

        var = self._canvas.get_variable_value(self._param.split_ref) if line is None else line
        if var is None:
            var = ""
        assert isinstance(var, str), f"The input variable is not a string: {type(var)}"
        self.set_input_value(self._param.split_ref, var)

        res = []
        for i, s in enumerate(re.split(r"(%s)" % ("|".join([re.escape(d) for d in self._param.delimiters])), var, flags=re.DOTALL)):
            if i % 2 == 1:
                continue
            res.append(s)
        self.set_output("result", res)

    async def _merge(self, kwargs: dict[str, Any] | None = None) -> None:
        if self.check_if_canceled("StringTransform merge processing"):
            return

        script = self._param.script
        script, bindings, context = await self.get_kwargs(script, kwargs, self._param.delimiters[0])
        self.set_output("result", await asyncio.to_thread(self._render, script, bindings, context))

    def _render(self, script: str, bindings: dict[str, Any], context: dict[str, Any]) -> str:
        if self._is_jinjia2(script):
            template = _jinja2_sandbox.from_string(script)
            try:
                script = template.render(context)
            except Exception:
                pass

        for k, v in bindings.items():
            script = script.replace(k, self._stringify_message_value(v, fallback_to_str=True))
        return script

    def thoughts(self) -> str:
        return f"It's {self._param.method}ing."
