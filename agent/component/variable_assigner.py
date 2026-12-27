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
import numbers
import os
from abc import ABC
from collections.abc import Iterator
from copy import deepcopy
from typing import Any

from agent.component.assignment_state import _current, _VariableWrites, publish_assignments, root_path
from agent.component.base import ComponentBase, ComponentParamBase
from api.utils.api_utils import timeout
from common.variable_utils import get_variable_param_value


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
        return {"items": {"type": "line", "name": "Items"}}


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
            self._views[id(local)] = (value, local)
        local = self._views[id(value)][1]
        return _UNKNOWN if id(local) in self._uncertain_lists else local

    def uncertain_append(self, items: Any) -> None:
        # An append whose type check depends on a rendered value might
        # also change any other reference to the same list.
        if isinstance(items, list):
            self._uncertain_lists.add(id(items))

    def _path(self, ref: str) -> tuple[str, tuple[str, ...]]:
        # Canvas has checked the owner before resuming the reference iterator.
        # Dots in a global name are literal, only component outputs have paths.
        key, children = root_path(ref)
        if key not in self._roots:
            owner, sep, name = key.partition("@")
            if not sep:
                self._roots[key] = self._canvas.globals.get(key, _UNKNOWN)
            else:
                outputs = self._canvas.get_component_obj(owner).get_param("outputs")
                self._roots[key] = outputs.get(name, {}).get("value", "")
        return key, children

    def record_access(self, ref: str, operator: str | None, reads: set[tuple[Any, ...]], writes: set[tuple[Any, ...]]) -> None:
        """Record the paths and aliases observed before this operation changes the view."""
        key, parts = self._path(ref)
        reads.add((key, *parts))
        writing = operator is not None
        if writing:
            writes.add((key, *parts))
        value = self._view(self._roots[key])
        for index, child in enumerate(parts):
            if not isinstance(value, (dict, list, tuple)):
                return
            identity = self._identity(value)
            if index == 0 and writing and not value:
                # The setter tests root emptiness before detaching. A sibling
                # can populate it via a nested alias, changing that decision.
                # Two detached roots do not write the original container.
                reads.add((identity,))
                writing = False
            path = (identity, *parts[index:])
            reads.add(path)
            if writing:
                writes.add(path)
            value = self._view(get_variable_param_value(value, child))
        if writing and operator == "append" and isinstance(value, list):
            writes.add((self._identity(value),))
        # Reading an object as a whole also observes its nested aliases.
        seen: set[int] = set()
        pending = [value]
        while pending:
            current = self._view(pending.pop())
            if not isinstance(current, (list, tuple, dict)) or id(current) in seen:
                continue
            seen.add(id(current))
            reads.add((self._identity(current),))
            pending.extend(current.values() if isinstance(current, dict) else current)

    def _identity(self, value: Any) -> int:
        return id(self._views[id(value)][0]) if id(value) in self._views else id(value)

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
        for ref, _ in self._references():
            yield ref

    def _references(self, preview: _AssignmentPreview | None = None) -> Iterator[tuple[str, str | None]]:
        # Assignments bypass ComponentBase.inputs. Both the destination and
        # reference operands are read during invocation, even for overwrite.
        if not isinstance(self._param.variables, list):
            return
        # Ordered conflict checks also need to follow aliases created by
        # an earlier operation. For ordinary dependency checks only templates
        # require a view of the earlier assignments.
        if preview is not None:
            last_use = len(self._param.variables) - 1
        else:
            preview = _AssignmentPreview(self._canvas)
            last_use = -1
            for index, item in enumerate(self._param.variables):
                if isinstance(item, dict) and item.get("operator") == "set" and isinstance(item.get("parameter"), str) and "{" in item["parameter"]:
                    last_use = index
        for index, item in enumerate(self._param.variables):
            if not isinstance(item, dict) or not isinstance(item.get("variable"), str):
                continue
            target = item["variable"]
            operator, parameter = item.get("operator"), item.get("parameter")
            yield target, operator
            if operator in ("overwrite", "append", "extend") and isinstance(parameter, str):
                yield parameter, None
            if index > last_use:
                continue

            current = preview.read(target)
            if operator == "set" and (current is _UNKNOWN or self._interpolates(current)):
                # Do not render the template. Its text might later be parsed
                # as JSON, so a nested read cannot assume a missing child.
                result: Any = parameter if current is not _UNKNOWN else _UNKNOWN
                if isinstance(parameter, str):
                    for match in self.variable_ref_patt_re.finditer(parameter):
                        yield match.group(1), None
                        result = _UNKNOWN
            elif index < last_use:
                result = self._preview_result(preview, current, operator, parameter)
            else:
                continue
            if index < last_use:
                preview.write(target, result)

    def _preview_result(self, preview: _AssignmentPreview, current: Any, operator: str | None, parameter: Any) -> Any:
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

    def _invoke(self, *, _assignment_batch: list[_VariableWrites] | None = None, **kwargs: Any) -> None:
        # Only an isolated single-step run may supply a new list. The DAG
        # scheduler already checked conflicts against the saved assignments.
        items = self._param.variables
        if _assignment_batch is None and "items" in kwargs:
            override = kwargs["items"]
            if isinstance(override, str) and override.strip():
                override = json.loads(override)
            if override is not None and override != "":
                if not isinstance(override, list):
                    raise ValueError("Items must be a list of assignments.")
                items = override
        if not isinstance(items, list):
            return
        writes = _VariableWrites(self._canvas)
        self._evaluate(writes, items)
        if _assignment_batch is None:
            publish_assignments(self._canvas, [writes])
        else:
            _assignment_batch.append(writes)

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)))
    def _evaluate(self, writes: _VariableWrites, items: list[dict[str, Any]]) -> None:
        # timeout executes this body on a worker that may outlive its caller.
        # Only the waiting caller can publish after a successful return.
        token = _current.set(writes)
        try:
            self._apply(items)
            writes.check_result()
        finally:
            _current.reset(token)

    def _apply(self, items: list[dict[str, Any]]) -> None:
        for item in items:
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

    def _operate(self, variable: Any, operator: str, parameter: Any) -> Any:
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
            raise ValueError("Unsupported variable operator.")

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
        return deepcopy(parameter)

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


def check_assignment_conflicts(nodes: list[ComponentBase]) -> None:
    """A node can read its own writes. Siblings cannot rely on executor order."""
    if len(nodes) < 2 or not any(isinstance(node, VariableAssigner) for node in nodes):
        return

    def overlaps(a: set[tuple[Any, ...]], b: set[tuple[Any, ...]]) -> bool:
        return any(p[:n] in other for paths, other in ((a, b), (b, a)) for p in paths for n in range(1, len(p) + 1))

    prior_reads: set[tuple[Any, ...]] = set()
    prior_writes: set[tuple[Any, ...]] = set()
    # Retain each view for the check so local container identities cannot
    # be reused while comparing another node.
    previews = [_AssignmentPreview(node._canvas) for node in nodes]
    for node, preview in zip(nodes, previews, strict=True):
        reads: set[tuple[Any, ...]] = set()
        writes: set[tuple[Any, ...]] = set()
        references = node._references(preview) if isinstance(node, VariableAssigner) else ((ref, None) for ref in node.iter_variable_references())
        for ref, operator in references:
            preview.record_access(ref, operator, reads, writes)
        if overlaps(writes, prior_reads) or overlaps(reads, prior_writes):
            raise ValueError("Conflicting variable assignments")
        prior_reads.update(reads)
        prior_writes.update(writes)
