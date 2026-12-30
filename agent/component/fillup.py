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
import json
from collections.abc import Iterator
from functools import partial
from typing import Any

from agent.component.base import ComponentBase, ComponentParamBase
from agent.persondata_input import is_persondata_input


class UserFillUpParam(ComponentParamBase):
    def __init__(self) -> None:
        super().__init__()
        self.enable_tips = True
        self.tips = "Please fill up the form"
        self.layout_recognize = ""
        self.file_refs: dict[str, list[dict[str, str]]] = {}

    def check(self) -> bool:
        return True


class UserFillUp(ComponentBase):
    component_name = "UserFillUp"

    def _merge_runtime_inputs(self, runtime_inputs: dict[str, Any] | None) -> dict[str, Any]:
        # Await Response must not consume the initial question.
        return runtime_inputs or {}

    def reset(self, only_output: bool = False) -> None:
        super().reset(only_output)
        self._param.file_refs = {}

    async def _resolve_input_value(self, name: str, value: Any, layout_recognize: str | None) -> Any:
        if is_persondata_input(value):
            raise ValueError("Unsupported workflow input type: person_data")
        if not isinstance(value, dict):
            return value
        if "file" in str(value.get("type", "")).lower():
            if value.get("optional") and value.get("value") is None:
                return None
            files = value["value"] if isinstance(value["value"], list) else [value["value"]]
            parsed = await self._canvas.get_files_async(files, layout_recognize=layout_recognize)
            # Other components consume parsed text. Retain only validated IDs
            # alongside it for a downstream chunker, including after a pause.
            self._param.file_refs[name] = [{"id": item["id"]} for item in files]
            return parsed
        raw = value.get("value")
        if value.get("type") == "object" and isinstance(raw, str) and raw.strip():
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                # Existing clients can send unfinished JSON while debugging.
                return raw
        return raw

    def iter_variable_references(self) -> Iterator[str]:
        if self.component_name == "UserFillUp" and self._param.enable_tips:
            for _, ref in self._iter_input_references(self._param.tips):
                yield ref

    def prepare_form(self) -> None:
        self._clear_form_values()
        self._render_tips()

    def _render_tips(self) -> None:
        if not self._param.enable_tips:
            self.set_output("tips", "")
            return
        # Substitute only the saved template. A previous answer is literal
        # display text and may contain backslashes or more variable names.
        values: dict[str, str] = {}
        for key, field in self.get_input_elements_from_text(self._param.tips).items():
            value = field["value"]
            if isinstance(value, partial):
                values[key] = "".join(value())
            elif isinstance(value, list):
                values[key] = ",".join(str(item) for item in value)
            elif value is None:
                values[key] = ""
            elif isinstance(value, str):
                values[key] = value
            else:
                values[key] = json.dumps(value, ensure_ascii=False)
        self.set_output("tips", self.string_format(self._param.tips, values))

    async def _invoke_async(self, **kwargs: Any) -> None:
        if self.check_if_canceled("UserFillUp processing"):
            return

        self._render_tips()
        self._param.file_refs = {}
        layout_recognize = self._param.layout_recognize or None
        merged_inputs = self._merge_runtime_inputs(kwargs.get("inputs"))
        if not merged_inputs:
            self._clear_form_values()
        for k, v in merged_inputs.items():
            if self.check_if_canceled("UserFillUp processing"):
                return
            v = await self._resolve_input_value(k, v, layout_recognize)
            self.set_output(k, v)
            # Parallel forms receive one shared payload. A sibling answer
            # must never become a required field on the next loop iteration.
            if k in self.get_input_elements():
                self.set_input_value(k, v)

    def _clear_form_values(self) -> None:
        for key, field in self.get_input_elements().items():
            if not isinstance(field, dict):
                continue
            if "file" in str(field.get("type", "")).lower() and field.get("optional"):
                continue
            field["value"] = None
            if key in self._param.outputs:
                self.set_output(key, None)

    def thoughts(self) -> str:
        return "Waiting for your input..."
