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
from typing import Any

from agent.component.fillup import UserFillUp, UserFillUpParam


class BeginParam(UserFillUpParam):
    """
    Define the Begin component parameters.
    """

    def __init__(self):
        super().__init__()
        self.mode = "conversational"
        self.prologue = "Hi! I'm your smart assistant. What can I do for you?"

    def check(self):
        self.check_valid_value(self.mode, "The 'mode' should be either `conversational` or `task`", ["conversational", "task", "Webhook"])

    def get_input_form(self) -> dict[str, dict]:
        return self.inputs


class Begin(UserFillUp):
    component_name = "Begin"

    def _merge_runtime_inputs(self, runtime_inputs: dict[str, Any] | None) -> dict[str, Any]:
        if runtime_inputs:
            return runtime_inputs
        fields = self.get_input_elements()
        query = self._canvas.globals.get("sys.query")
        if not fields or query is None or query == "":
            return {}
        if isinstance(query, dict):
            return {k: v if isinstance(v, dict) and "value" in v else {"value": v} for k, v in query.items() if k in fields}
        if len(fields) == 1:
            return {next(iter(fields)): {"value": query}}
        return {}

    async def _invoke_async(self, **kwargs: Any) -> None:
        if self.check_if_canceled("Begin processing"):
            return
        self._param.file_refs = {}
        for k, value in self._merge_runtime_inputs(kwargs.get("inputs")).items():
            if self.check_if_canceled("Begin processing"):
                return
            resolved = await self._resolve_input_value(k, value, self._param.layout_recognize or None)
            self.set_output(k, resolved)
            self.set_input_value(k, resolved)

    def thoughts(self) -> str:
        return ""
