"""Validate the compiler's single source independently of canvas execution."""

from __future__ import annotations

from typing import Any, NamedTuple

GROUP_FIELD = "compilation_template_group_id"
TEMPLATE_FIELD = "compilation_template_id"
BUILTIN_FIELD = "builtin_compiler_id"
SELECTION_FIELDS = frozenset((GROUP_FIELD, TEMPLATE_FIELD, BUILTIN_FIELD))
_RETIRED = frozenset(("variant", "compilation_template_ids", "template_ids", "compilation_template_group_ids", "template_group_ids", "group_ids"))
_RESELECT = "Compiler selection has changed. Choose one template group, template or built-in compiler."


class CompilerSelection(NamedTuple):
    field: str
    value: str

    def parameters(self) -> dict[str, str]:
        return {self.field: self.value} if self.field else {}


def compiler_selection(params: object, *, required: bool = True) -> CompilerSelection:
    if not isinstance(params, dict) or _RETIRED.intersection(params):
        raise ValueError(_RESELECT)
    fields = SELECTION_FIELDS.intersection(params)
    if not required and not fields:
        return CompilerSelection("", "")
    if len(fields) != 1:
        raise ValueError(_RESELECT)
    field = next(iter(fields))
    value = params[field]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(_RESELECT)
    return CompilerSelection(field, value.strip())


def compiler_parameters(params: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Override the selection as a whole, including a switch of source type."""
    compiler_selection(params, required=False)
    replacement = compiler_selection(override, required=False)
    base = {k: v for k, v in params.items() if not replacement.field or k not in SELECTION_FIELDS}
    return {**base, **override}


def validate_compiler_selectors(dsl: dict[str, Any], *, required: bool = False) -> None:
    """Allow unconfigured drafts. Never let the editable mirror silently change a selection."""
    definition = dsl.get("dsl", dsl)
    if not isinstance(definition, dict) or not isinstance(definition.get("components"), dict):
        return
    selections = {}
    for key, node in definition["components"].items():
        if not isinstance(node, dict):
            continue
        obj = node.get("obj", {})
        if not isinstance(obj, dict) or str(obj.get("component_name", "")).strip().casefold() != "compiler":
            continue
        for wrapper in (node, obj, node.get("params")):
            if isinstance(wrapper, dict) and (SELECTION_FIELDS | _RETIRED).intersection(wrapper):
                raise ValueError(_RESELECT)
        selections[key] = compiler_selection(obj.get("params", {}), required=required)
    graph = definition.get("graph")
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        return
    seen: set[str] = set()
    for node in graph["nodes"]:
        if not isinstance(node, dict) or not isinstance(key := node.get("id"), str):
            continue
        data = node.get("data")
        if key not in selections or not isinstance(data, dict) or "form" not in data:
            continue
        if key in seen or compiler_selection(data["form"], required=required) != selections[key]:
            raise ValueError(_RESELECT)
        seen.add(key)
