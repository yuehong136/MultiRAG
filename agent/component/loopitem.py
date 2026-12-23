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
from abc import ABC
from typing import Any

from agent.component.base import ComponentBase, ComponentParamBase
from common.variable_utils import normalize_variable_ref


class LoopItemParam(ComponentParamBase):
    """
    Define the LoopItem component parameters.
    """

    def check(self) -> bool:
        return True


class LoopItem(ComponentBase, ABC):
    component_name = "LoopItem"

    @property
    def _idx(self) -> int:
        # Session restore trusts definitions from the published snapshot
        # and restores runtime values only from inputs and outputs.
        index = self.output("_loop_iteration")
        if index is None or index == "":
            return 0
        if type(index) is not int or index < -1:
            raise ValueError("Invalid loop iteration")
        return index

    @_idx.setter
    def _idx(self, value: int) -> None:
        self.set_output("_loop_iteration", value)

    def _invoke(self, **kwargs: Any) -> None:
        if self.check_if_canceled("LoopItem processing"):
            return
        parent = self.get_parent()
        maximum_loop_count = parent._param.maximum_loop_count
        if self._idx >= maximum_loop_count:
            self._idx = -1
            return
        if self._idx > 0:
            if self.check_if_canceled("LoopItem processing"):
                return
        self._idx += 1
        # Resolve termination inside the component so a malformed predicate
        # fails this marker before Canvas reports its completion.
        if self._should_end():
            self._idx = -1

    def evaluate_condition(self, var: Any, operator: str, value: Any) -> bool:
        if isinstance(var, str):
            if operator == "contains":
                return value in var
            elif operator == "not contains":
                return value not in var
            elif operator == "start with":
                return var.startswith(value)
            elif operator == "end with":
                return var.endswith(value)
            elif operator == "is":
                return var == value
            elif operator == "is not":
                return var != value
            elif operator == "empty":
                return var == ""
            elif operator == "not empty":
                return var != ""

        elif isinstance(var, bool):
            if operator == "is":
                return var is value
            elif operator == "is not":
                return var is not value
            elif operator == "empty":
                return var is None
            elif operator == "not empty":
                return var is not None

        elif isinstance(var, (int, float)):
            if operator == "=":
                return var == value
            elif operator == "≠":
                return var != value
            elif operator == ">":
                return var > value
            elif operator == "<":
                return var < value
            elif operator == "≥":
                return var >= value
            elif operator == "≤":
                return var <= value
            elif operator == "empty":
                return var is None
            elif operator == "not empty":
                return var is not None

        elif isinstance(var, dict):
            if operator == "empty":
                return len(var) == 0
            elif operator == "not empty":
                return len(var) > 0

        elif isinstance(var, list):
            if operator == "contains":
                return value in var
            elif operator == "not contains":
                return value not in var

            elif operator == "is":
                return var == value
            elif operator == "is not":
                return var != value

            elif operator == "empty":
                return len(var) == 0
            elif operator == "not empty":
                return len(var) > 0
        elif var is None:
            if operator == "empty":
                return True
            return False

        raise Exception(f"Invalid operator: {operator}")

    def end(self) -> bool:
        return self._idx == -1

    def _condition_value(self, ref: str) -> Any:
        # The body has no value at the first marker or on a skipped branch.
        # Never read a preview or an earlier iteration to decide termination.
        if not self._canvas.variable_available(ref):
            owner = normalize_variable_ref(ref).partition("@")[0]
            node = self._canvas.get_component(owner)
            if node and node.get("parent_id") == self.get_parent()._id:
                return None
        return self._canvas.get_variable_value(ref)

    def _should_end(self) -> bool:
        parent = self.get_parent()
        logical_operator = parent._param.logical_operator if hasattr(parent._param, "logical_operator") else "and"
        conditions = []
        for item in parent._param.loop_termination_condition:
            if not item.get("variable") or not item.get("operator"):
                raise ValueError("Loop condition is incomplete.")
            var = self._condition_value(item["variable"])
            operator = item["operator"]
            input_mode = item.get("input_mode", "constant")

            if input_mode == "variable":
                value = self._condition_value(item.get("value", ""))
            elif input_mode == "constant":
                value = item.get("value", "")
            else:
                raise ValueError("Invalid input mode.")
            conditions.append(self.evaluate_condition(var, operator, value))
        should_end = all(conditions) if logical_operator == "and" else any(conditions) if logical_operator == "or" else None
        if should_end is None:
            raise ValueError("Invalid logical operator,should be 'and' or 'or'.")

        # Without predicates the configured iteration limit is the only stop condition.
        return bool(conditions and should_end)

    def next(self):
        if self._idx == -1:
            self._idx = 0
        else:
            self._idx += 1
            if self._idx >= len(self._items):
                self._idx = -1
        return False

    def thoughts(self) -> str:
        return "Next turn..."
