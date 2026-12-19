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
import re
from functools import partial
from typing import Any

from agent.component.base import ComponentBase, ComponentParamBase
from agent.persondata_input import is_persondata_input


class UserFillUpParam(ComponentParamBase):
    def __init__(self):
        super().__init__()
        self.enable_tips = True
        self.tips = "Please fill up the form"
        self.layout_recognize = ""

    def check(self) -> bool:
        return True


class UserFillUp(ComponentBase):
    component_name = "UserFillUp"

    def _merge_runtime_inputs(self, runtime_inputs: dict[str, Any] | None) -> dict[str, Any]:
        # Await Response must not consume the initial question.
        return runtime_inputs or {}

    def _resolve_input_value(self, value: Any, layout_recognize: str | None) -> Any:
        if is_persondata_input(value):
            raise ValueError("Unsupported workflow input type: person_data")
        if not isinstance(value, dict):
            return value
        if "file" in str(value.get("type", "")).lower():
            if value.get("optional") and value.get("value") is None:
                return None
            files = value["value"]
            return self._canvas.get_files(files if isinstance(files, list) else [files], layout_recognize=layout_recognize)
        return value.get("value")

    def _invoke(self, **kwargs: Any) -> None:
        if self.check_if_canceled("UserFillUp processing"):
            return

        if self._param.enable_tips:
            content = self._param.tips
            for k, v in self.get_input_elements_from_text(self._param.tips).items():
                v = v["value"]
                ans = ""
                if isinstance(v, partial):
                    for t in v():
                        ans += t
                elif isinstance(v, list):
                    ans = ",".join([str(vv) for vv in v])
                elif not isinstance(v, str):
                    try:
                        ans = json.dumps(v, ensure_ascii=False)
                    except Exception:
                        pass
                else:
                    ans = v
                if not ans:
                    ans = ""
                content = re.sub(r"\{%s\}" % k, ans, content)

            self.set_output("tips", content)
        layout_recognize = self._param.layout_recognize or None
        for k, v in self._merge_runtime_inputs(kwargs.get("inputs")).items():
            if self.check_if_canceled("UserFillUp processing"):
                return
            v = self._resolve_input_value(v, layout_recognize)
            self.set_output(k, v)

    def thoughts(self) -> str:
        return "Waiting for your input..."
