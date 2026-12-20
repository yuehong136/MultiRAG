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
import os
from abc import ABC
from typing import Any

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout
from common.exceptions import ToolError


class WenCaiParam(ToolParamBase):
    """
    Define the WenCai component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "iwencai",
            "description": "WenCai stock screening is unavailable.",
            "parameters": {"query": {"type": "string", "description": "The question/conditions to select stocks.", "default": "{sys.query}", "required": True}},
        }
        super().__init__()
        self.top_n = 10
        self.query_type = "stock"

    def check(self) -> None:
        self.check_positive_integer(self.top_n, "Top N")
        self.check_valid_value(self.query_type, "Query type", ["stock", "zhishu", "fund", "hkstock", "usstock", "threeboard", "conbond", "insurance", "futures", "lccp", "foreign_exchange"])

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Query", "type": "line"}}


class WenCai(ToolBase, ABC):
    component_name = "WenCai"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12)))
    def _invoke(self, **kwargs: Any) -> str | None:
        self._param.outputs.pop("_ERROR", None)
        self.set_output("report", "")
        if self.check_if_canceled("WenCai processing"):
            return
        if not str(kwargs.get("query") or "").strip():
            return ""
        # Existing workflows can still be opened, but no data provider is configured.
        raise ToolError("WenCai is unavailable", code="tool_unavailable")

    def thoughts(self) -> str:
        return "WenCai is unavailable."
