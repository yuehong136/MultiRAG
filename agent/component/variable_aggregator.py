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

import json
import os
from typing import Any

from agent.component.base import ComponentBase, ComponentParamBase
from common.connection_utils import timeout


class VariableAggregatorParam(ComponentParamBase):
    """
    Parameters for VariableAggregator

    - groups: list of dicts {"group_name": str, "variables": [variable selectors]}
    """

    def __init__(self):
        super().__init__()
        # each group expects: {"group_name": str, "variables": List[str]}
        self.groups = []

    def check(self):
        self.check_empty(self.groups, "[VariableAggregator] groups")
        for g in self.groups:
            if not g.get("group_name"):
                raise ValueError("[VariableAggregator] group_name can not be empty!")
            if not g.get("variables"):
                raise ValueError(f"[VariableAggregator] variables of group `{g.get('group_name')}` can not be empty")
            if not isinstance(g.get("variables"), list):
                raise ValueError(f"[VariableAggregator] variables of group `{g.get('group_name')}` should be a list of strings")

    def get_input_form(self) -> dict[str, dict]:
        return {
            "variables": {
                "name": "Variables",
                "type": "line",
            }
        }


class VariableAggregator(ComponentBase):
    component_name = "VariableAggregator"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 3)))
    def _invoke(self, **kwargs: Any) -> None:
        groups = self._param.groups
        self._param.outputs.pop("_ERROR", None)
        for group in groups:
            if group["group_name"] in self._param.outputs:
                self.set_output(group["group_name"], None)
        values = None
        if "variables" in kwargs:
            raw = kwargs["variables"]
            supplied = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(supplied, list):
                if len(groups) != 1:
                    raise ValueError("Use a reference map for multiple groups")
                for item in supplied:
                    if item:
                        self.set_output(groups[0]["group_name"], item)
                        break
                return
            if not isinstance(supplied, dict):
                raise ValueError("Expected an array or a reference map")
            values = supplied
        for group in groups:
            gname = group["group_name"]
            self.set_input_value(f"{gname}.variables", list(group["variables"]))
            for selector in group["variables"]:
                ref = selector if isinstance(selector, str) else selector["value"]
                if values is not None:
                    val = values.get(ref)
                else:
                    if not self._canvas.variable_available(ref):
                        continue
                    val = self._canvas.get_variable_value(ref)
                if val:
                    self.set_output(gname, val)
                    break

    @staticmethod
    def _to_object(value: Any) -> Any:
        # Try to convert value to serializable object if it has to_object()
        try:
            return value.to_object()  # type: ignore[attr-defined]
        except Exception:
            return value

    def thoughts(self) -> str:
        return "Aggregating variables from canvas and grouping as configured."
