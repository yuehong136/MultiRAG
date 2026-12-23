"""Read the static UserFillUp contract at a trusted Canvas position.

No component instantiation, template evaluation, graph traversal or stored answer
reuse. The caller owns authorization, the snapshot and each visit's revision.
"""

from __future__ import annotations

import math
import re
from typing import Any

from api.run_platform.commands import MAX_REQUEST_BYTES, canonical

_MAX_FORMS = 32
_MAX_FIELDS = 128
_TYPES = {"line", "paragraph", "number", "boolean"}
_SPEC_KEYS = {"type", "optional"}
_INPUT_KEYS = _SPEC_KEYS | {"name", "value", "options", "description", "placeholder"}
_INVALID = "Invalid or unsupported form."


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(_INVALID)


def _mapping(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(_INVALID)
    return value


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\w[\w:-]{0,127}", value) or value in {"__proto__", "prototype", "constructor"}:
        raise ValueError(_INVALID)
    _require(len(value.encode("utf-8")) <= 128)
    return value


def _bounded(payload: dict[str, Any]) -> None:
    try:
        size = len(canonical(payload))
    except ValueError:
        raise ValueError(_INVALID) from None
    _require(size <= MAX_REQUEST_BYTES)


def _params(node: dict[str, Any], kind: str) -> dict[str, Any]:
    obj = _mapping(node.get("obj"))
    _require(obj.get("component_name") == kind)
    params = _mapping(obj.get("params"))
    _require(not params.get("file_refs") and not params.get("exception_goto"))
    return params


def _static(value: object) -> bool:
    return value is None or (isinstance(value, str) and "{" not in value and "}" not in value)


def _fields(raw: object, *, from_dsl: bool) -> dict[str, Any]:
    fields = _mapping(raw)
    _require(0 < len(fields) <= _MAX_FIELDS)
    result = {}
    for key, field in fields.items():
        name = _identifier(key)
        spec = _mapping(field)
        kind = spec.get("type")
        optional = spec.get("optional", False)
        _require(isinstance(kind, str) and kind in _TYPES and isinstance(optional, bool))
        if from_dsl:
            # Only static scalar inputs. Neither display text nor previous
            # input/output values are part of the public wait contract.
            _require(spec.keys() <= _INPUT_KEYS and spec.get("options") in (None, []))
            _require(all(_static(spec.get(k)) for k in ("name", "description", "placeholder")))
            _require(spec.get("value") is None or isinstance(spec["value"], str | bool | int | float))
        else:
            _require(spec.keys() == _SPEC_KEYS)
        result[name] = {"type": kind, "optional": optional}
    return result


def validate_position(snapshot: dict[str, Any], component_ids: tuple[str, ...]) -> dict[str, Any]:
    """Project exactly the host-selected instances, including a later loop visit."""
    components = _mapping(_mapping(snapshot).get("components"))
    _require(isinstance(component_ids, tuple) and 0 < len(component_ids) <= _MAX_FORMS)
    forms: dict[str, Any] = {}
    count = 0
    for component_id in component_ids:
        node_id = _identifier(component_id)
        _require(node_id not in forms)
        params = _params(_mapping(components.get(node_id)), "UserFillUp")
        _require(_static(params.get("tips")))
        fields = _fields(params.get("inputs"), from_dsl=True)
        count += len(fields)
        _require(count <= _MAX_FIELDS)
        forms[node_id] = fields
    _bounded(forms)
    return forms


def first_position(snapshot: dict[str, Any]) -> tuple[str, ...]:
    """Accept only one ordinary Begin with an unambiguous form-only first step."""
    components = _mapping(_mapping(snapshot).get("components"))
    begin = _mapping(components.get("begin"))
    params = _params(begin, "Begin")
    _require(params.get("mode", "conversational") in ("conversational", "task") and params.get("inputs", {}) == {})
    _require(begin.get("parent_id") in (None, "") and begin.get("upstream", []) == [])
    children = begin.get("downstream")
    if not isinstance(children, list) or not 0 < len(children) <= _MAX_FORMS:
        raise ValueError(_INVALID)
    position = tuple(_identifier(child) for child in children)
    validate_position(snapshot, position)
    # Verify both directions of the saved execution edges. Other branches
    # after the form and disconnected draft components are never scheduled.
    for node_id, raw in components.items():
        if node_id == "begin":
            continue
        node = _mapping(raw)
        _require(_mapping(node.get("obj")).get("component_name") != "Begin")
        incoming, outgoing = node.get("upstream", []), node.get("downstream", [])
        _require(isinstance(incoming, list) and isinstance(outgoing, list))
        if node_id in position:
            _require(incoming == ["begin"] and node.get("parent_id") in (None, ""))
        else:
            _require("begin" not in incoming)
        _require(all(child != "begin" and child not in position for child in outgoing))
    return position


def _validate_value(kind: str, value: object) -> None:
    if kind in ("line", "paragraph"):
        _require(isinstance(value, str) and len(value) <= MAX_REQUEST_BYTES and "\x00" not in value)
    elif kind == "number":
        _require(type(value) is int or (isinstance(value, float) and math.isfinite(value)))
    else:
        _require(isinstance(value, bool))


def validate_answer(forms: dict[str, Any], response: dict[str, dict[str, Any]]) -> None:
    """Check the whole frozen wait group before consuming any request or input."""
    _require(0 < len(_mapping(forms)) <= _MAX_FORMS and forms.keys() == _mapping(response).keys())
    count = 0
    for component_id, raw in forms.items():
        answers = _mapping(response[_identifier(component_id)])
        fields = _fields(raw, from_dsl=False)
        count += len(fields)
        _require(count <= _MAX_FIELDS and answers.keys() <= fields.keys())
        for key, spec in fields.items():
            if key in answers:
                _validate_value(spec["type"], answers[key])
            else:
                _require(spec["optional"])
    _bounded(response)
