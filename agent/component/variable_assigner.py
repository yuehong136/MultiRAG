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
import numbers
import os
import re
from abc import ABC
from collections.abc import Iterator
from typing import Any

from agent.component.base import ComponentBase, ComponentParamBase
from api.utils.api_utils import timeout
from common.variable_utils import get_variable_param_value, normalize_variable_ref


class VariableAssignerParam(ComponentParamBase):
    """
    Define the Variable Assigner component parameters.
    """

    def __init__(self):
        super().__init__()
        self.variables = []

    def check(self):
        return True

    def get_input_form(self) -> dict[str, dict]:
        return {"items": {"type": "json", "name": "Items"}}


# Distinct from a stored null. In particular, append/extend turn a real
# null into a list but cannot assume that an unresolved value is a list.
_UNKNOWN = object()


def _cleared_value(variable: Any) -> Any:
    if isinstance(variable, list):
        return []
    elif isinstance(variable, str):
        return ""
    elif isinstance(variable, dict):
        return {}
    elif isinstance(variable, bool):
        return False
    elif isinstance(variable, int):
        return 0
    elif isinstance(variable, float):
        return 0.0
    else:
        return None


def _removed_value(variable: Any, *, first: bool) -> list[Any] | str:
    if not isinstance(variable, list):
        return "ERROR:VARIABLE_NOT_LIST"
    # Removing from an empty list preserves aliases for later in-place appends.
    if not variable:
        return variable
    return variable[1:] if first else variable[:-1]


class _AssignmentPreview:
    """Inspect stored types in operation order without invoking Canvas getters or setters."""

    def __init__(self, canvas: Any) -> None:
        self._canvas = canvas
        self._roots: dict[str, Any] = {}
        # Preserve shared containers on overwrite. Keep originals alive so a
        # later replacement cannot reuse an earlier container's identity.
        self._views: dict[int, tuple[Any, Any]] = {}
        self._uncertain_lists: set[int] = set()

    def _view(self, value: Any) -> Any:
        if not isinstance(value, (dict, list)):
            return value
        if id(value) not in self._views:
            local = dict.copy(value) if isinstance(value, dict) else list.copy(value)
            self._views[id(value)] = (value, local)
            self._views[id(local)] = (local, local)
        local = self._views[id(value)][1]
        return _UNKNOWN if id(local) in self._uncertain_lists else local

    def uncertain_append(self, items: Any) -> None:
        # An append whose type check depends on a rendered value might
        # also change any other reference to the same list.
        if isinstance(items, list):
            self._uncertain_lists.add(id(items))

    def _path(self, ref: str) -> tuple[str, list[str]]:
        # Canvas has checked the owner before resuming the reference iterator.
        # Dots in a global name are literal, only component outputs have paths.
        ref = normalize_variable_ref(ref)
        owner, sep, path = ref.partition("@")
        if not sep:
            if ref not in self._roots:
                self._roots[ref] = self._canvas.globals.get(ref, _UNKNOWN)
            return ref, []
        root, _, rest = path.partition(".")
        key = f"{owner}@{root}"
        if key not in self._roots:
            outputs = self._canvas.get_component_obj(owner).get_param("outputs")
            self._roots[key] = outputs.get(root, {}).get("value", "")
        return key, rest.split(".") if rest else []

    def read(self, ref: str) -> Any:
        key, children = self._path(ref)
        value = self._view(self._roots[key])
        for child in children:
            # Reuse JSON decoding and list indexing, but never traverse an
            # arbitrary object's properties or consume a lazy component output.
            if value is None:
                return None
            if not child or type(value) not in (dict, list, tuple, str):
                return _UNKNOWN
            value = self._view(get_variable_param_value(value, child))
        return value

    def write(self, ref: str, value: Any) -> None:
        key, children = self._path(ref)
        if not children:
            self._roots[key] = value
            return
        # Graph.set_variable_value replaces an empty root. Nested dictionaries,
        # including empty ones, instead keep their identity on a child write.
        parent = self._view(self._roots[key])
        if parent is _UNKNOWN:
            return
        if type(parent) is not dict or not parent:
            parent = self._roots[key] = {}
        for child in children[:-1]:
            node = self._view(parent.get(child))
            if node is _UNKNOWN:
                return
            if type(node) is not dict:
                node = parent[child] = {}
            parent = node
        parent[children[-1]] = value


class VariableAssigner(ComponentBase, ABC):
    _param: VariableAssignerParam
    component_name = "VariableAssigner"
    _NO_PARAMETER_OPERATORS = {"clear", "remove_first", "remove_last"}

    def iter_variable_references(self) -> Iterator[str]:
        # Assignments bypass ComponentBase.inputs. Both the destination and
        # reference operands are read during invocation, even for overwrite.
        if not isinstance(self._param.variables, list):
            return
        # Only set templates need a view of earlier writes. In particular,
        # do not inspect outputs for ordinary counters or plain copies.
        last_template = -1
        for index, item in enumerate(self._param.variables):
            if isinstance(item, dict) and item.get("operator") == "set" and isinstance(item.get("parameter"), str) and "{" in item["parameter"]:
                last_template = index
        preview = _AssignmentPreview(self._canvas)
        for index, item in enumerate(self._param.variables):
            if not isinstance(item, dict) or not isinstance(item.get("variable"), str):
                continue
            target = item["variable"]
            yield target
            operator, parameter = item.get("operator"), item.get("parameter")
            if operator in ("overwrite", "append", "extend") and isinstance(parameter, str):
                yield parameter
            if index > last_template:
                continue

            current = preview.read(target)
            if operator == "set" and (current is _UNKNOWN or self._interpolates(current)):
                # Do not render the template. Its text might later be parsed
                # as JSON, so a nested read cannot assume a missing child.
                result: Any = parameter if current is not _UNKNOWN else _UNKNOWN
                if isinstance(parameter, str):
                    for match in re.finditer(self.variable_ref_patt, parameter):
                        yield match.group(1)
                        result = _UNKNOWN
            elif index < last_template:
                result = self._preview_result(preview, current, operator, parameter)
            else:
                continue
            if index < last_template:
                preview.write(target, result)

    def _preview_result(self, preview: _AssignmentPreview, current: Any, operator: str, parameter: Any) -> Any:
        # Overwrite replaces even an unknown value. Other operations must
        # not turn uncertainty into a definite type that bypasses a check.
        if operator == "overwrite" and isinstance(parameter, str):
            return preview.read(parameter)
        if current is _UNKNOWN:
            return _UNKNOWN
        if operator == "set":
            return parameter
        if operator == "clear":
            return _cleared_value(current)
        if operator in ("+=", "-=", "*=", "/="):
            # Only the numeric type matters. Invalid operations return text.
            if self.is_number(current) and self.is_number(parameter) and not (operator == "/=" and parameter == 0):
                return 0.0 if operator == "/=" or isinstance(current, float) or isinstance(parameter, float) else 0
            return ""
        if operator in ("append", "extend") and isinstance(parameter, str):
            source = preview.read(parameter)
            items = [] if current is None else current
            if source is _UNKNOWN:
                if operator == "append":
                    preview.uncertain_append(items)
                return _UNKNOWN
            if error := self._list_error(items, source, extend=operator == "extend"):
                return error
            if operator == "append":
                # Only the private view changes. Extend creates a new list.
                items.append(source)
                return items
            return items + source
        if operator in ("remove_first", "remove_last"):
            return _removed_value(current, first=operator == "remove_first")
        return _UNKNOWN

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)))
    def _invoke(self, **kwargs: Any) -> None:
        if not isinstance(self._param.variables, list):
            return

        for item in self._param.variables:
            if not isinstance(item, dict):
                raise ValueError("Variable is not complete.")
            variable = item.get("variable")
            operator = item.get("operator")
            parameter = item.get("parameter")
            if not isinstance(variable, str) or not variable or not isinstance(operator, str) or not operator:
                raise ValueError("Variable is not complete.")
            if operator not in self._NO_PARAMETER_OPERATORS and parameter is None:
                raise ValueError("Variable is not complete.")
            variable_value = self._canvas.get_variable_value(variable)
            new_variable = self._operate(variable_value, operator, parameter)
            self._canvas.set_variable_value(variable, new_variable)

    def _operate(self, variable, operator, parameter):
        if operator == "overwrite":
            return self._overwrite(parameter)
        elif operator == "clear":
            return self._clear(variable)
        elif operator == "set":
            return self._set(variable, parameter)
        elif operator == "append":
            return self._append(variable, parameter)
        elif operator == "extend":
            return self._extend(variable, parameter)
        elif operator == "remove_first":
            return self._remove_first(variable)
        elif operator == "remove_last":
            return self._remove_last(variable)
        elif operator == "+=":
            return self._add(variable, parameter)
        elif operator == "-=":
            return self._subtract(variable, parameter)
        elif operator == "*=":
            return self._multiply(variable, parameter)
        elif operator == "/=":
            return self._divide(variable, parameter)
        else:
            return

    def _overwrite(self, parameter):
        return self._canvas.get_variable_value(parameter)

    def _clear(self, variable: Any) -> Any:
        return _cleared_value(variable)

    @staticmethod
    def _interpolates(variable: Any) -> bool:
        return variable is None or isinstance(variable, str)

    def _set(self, variable: Any, parameter: Any) -> Any:
        if self._interpolates(variable):
            return self._canvas.get_value_with_variable(parameter)
        return parameter

    @staticmethod
    def _list_error(variable: Any, parameter: Any, *, extend: bool) -> str | None:
        if not isinstance(variable, list):
            return "ERROR:VARIABLE_NOT_LIST"
        if extend and not isinstance(parameter, list):
            return "ERROR:PARAMETER_NOT_LIST"
        if variable and (not extend or parameter) and not isinstance(parameter[0] if extend else parameter, type(variable[0])):
            return "ERROR:PARAMETER_NOT_LIST_ELEMENT_TYPE"
        return None

    def _append(self, variable: Any, parameter: str) -> list[Any] | str:
        value = self._canvas.get_variable_value(parameter)
        items = [] if variable is None else variable
        if error := self._list_error(items, value, extend=False):
            return error
        items.append(value)
        return items

    def _extend(self, variable: Any, parameter: str) -> list[Any] | str:
        value = self._canvas.get_variable_value(parameter)
        items = [] if variable is None else variable
        if error := self._list_error(items, value, extend=True):
            return error
        return items + value

    def _remove_first(self, variable: Any) -> list[Any] | str:
        return _removed_value(variable, first=True)

    def _remove_last(self, variable: Any) -> list[Any] | str:
        return _removed_value(variable, first=False)

    def is_number(self, value):
        if isinstance(value, bool):
            return False
        return isinstance(value, numbers.Number)

    def _add(self, variable, parameter):
        if self.is_number(variable) and self.is_number(parameter):
            return variable + parameter
        else:
            return "ERROR:VARIABLE_NOT_NUMBER or PARAMETER_NOT_NUMBER"

    def _subtract(self, variable, parameter):
        if self.is_number(variable) and self.is_number(parameter):
            return variable - parameter
        else:
            return "ERROR:VARIABLE_NOT_NUMBER or PARAMETER_NOT_NUMBER"

    def _multiply(self, variable, parameter):
        if self.is_number(variable) and self.is_number(parameter):
            return variable * parameter
        else:
            return "ERROR:VARIABLE_NOT_NUMBER or PARAMETER_NOT_NUMBER"

    def _divide(self, variable, parameter):
        if self.is_number(variable) and self.is_number(parameter):
            if parameter == 0:
                return "ERROR:DIVIDE_BY_ZERO"
            else:
                return variable / parameter
        else:
            return "ERROR:VARIABLE_NOT_NUMBER or PARAMETER_NOT_NUMBER"

    def thoughts(self) -> str:
        return "Assign variables from canvas."
