"""Validate the actual Graph component parameters without constructing a run."""

import copy
import re
from functools import cache
from typing import Any


@cache
def global_parser_keys() -> frozenset[str]:
    """Shared settings cannot be treated as node identifiers in a saved or running graph."""
    # The request schema also validates builtin pipelines through this module.
    from api.utils.document_parser_config import DocumentParserConfigPatch
    from api.utils.validation_utils import ParserConfig

    return frozenset(ParserConfig.model_fields.keys() | DocumentParserConfigPatch.model_fields.keys() | {"table_column_overrides", "field_map"})


def pipeline_definition(dsl: Any) -> dict[str, Any]:
    """Accept a stored canvas or an imported template wrapping the canvas."""
    if isinstance(dsl, dict) and "dsl" in dsl:
        dsl = dsl["dsl"]
    if not isinstance(dsl, dict) or not isinstance(dsl.get("components"), dict) or not dsl["components"]:
        raise ValueError("Invalid document pipeline definition.")
    return dsl


def pipeline_node_parameters(component: str, params: dict[str, Any]) -> dict[str, Any]:
    """Use the parser's direct file family in preference to its legacy setups entry."""
    current = dict(params)
    if component == "Parser" and "setups" in current:
        setups = current.pop("setups")
        if not isinstance(setups, dict):
            raise ValueError("Parser setups must be an object.")
        current = {**setups, **current}
    return current


def pipeline_defaults(dsl: dict[str, Any]) -> dict[str, Any]:
    """Project editable parameters of a validated canvas into a new dataset."""
    defaults: dict[str, Any] = {}
    for key, node in pipeline_definition(dsl)["components"].items():
        obj = node["obj"]
        if obj["component_name"] == "File":
            continue
        params = pipeline_node_parameters(obj["component_name"], copy.deepcopy(obj["params"]))
        params.pop("outputs", None)
        defaults[key] = params
    return defaults


def pipeline_with_parameters(dsl: dict[str, Any], config: dict[str, Any] | None) -> dict[str, Any]:
    """Overlay the document snapshot before constructing any components.

    Runtime replaces each provided top-level key as a unit, including a
    parser's entire file family. Saving a partial dataset patch is different:
    it retains the other settings in that family.
    """
    definition = copy.deepcopy(pipeline_definition(dsl))
    for key, node in definition["components"].items():
        if not config or key not in config:
            continue
        obj = node["obj"]
        values = config[key]
        if isinstance(values, dict):
            values = pipeline_node_parameters(obj["component_name"], values)
        if obj["component_name"] == "File" or not isinstance(values, dict) or "outputs" in values:
            raise ValueError(f"Invalid dataset parameters for pipeline component {key}.")
        obj["params"].update(copy.deepcopy(values))
    return definition


def validate_document_pipeline(dsl: Any) -> None:
    from agent.component import component_class
    from agent.component.base import ComponentBase
    from agent.dsl_migration import normalize_chunker_dsl

    definition = normalize_chunker_dsl(copy.deepcopy(pipeline_definition(dsl)))
    components = definition["components"]
    root = components.get("File")
    if not isinstance(root, dict) or not isinstance(root.get("obj"), dict) or root["obj"].get("component_name") != "File":
        raise ValueError("Document pipeline requires its File source root.")
    if root.get("upstream", []):
        raise ValueError("Document pipeline source cannot have an upstream edge.")
    path = definition.get("path", [])
    if not isinstance(path, list) or any(not isinstance(identifier, str) or identifier not in components for identifier in path):
        raise ValueError("Invalid document pipeline path.")
    if path:
        # Pipeline.run skips File for a saved execution path, while Graph.load
        # constructs fresh components without that run's outputs. Saving such
        # a definition would read stale/missing inputs for the new document.
        raise ValueError("Document pipeline definition contains a saved execution path.")

    def references(value: Any) -> None:
        if isinstance(value, str):
            for match in re.finditer(ComponentBase.variable_ref_patt, value):
                reference = match.group(1)
                if "@" in reference and reference.split("@", 1)[0] not in components:
                    raise ValueError("Invalid document pipeline variable reference.")
        elif isinstance(value, dict):
            for item in value.values():
                references(item)
        elif isinstance(value, list):
            for item in value:
                references(item)

    for identifier, component in components.items():
        if not isinstance(identifier, str) or not isinstance(component, dict) or not isinstance(component.get("obj"), dict):
            raise ValueError("Invalid document pipeline component.")
        obj = component["obj"]
        name, params = obj.get("component_name"), obj.get("params")
        if not isinstance(name, str) or name == "Begin" or not isinstance(params, dict):
            raise ValueError("Invalid document pipeline component parameters.")
        for direction in ["upstream", "downstream"]:
            edges = component.get(direction)
            if not isinstance(edges, list) or any(not isinstance(edge, str) or edge not in components for edge in edges):
                raise ValueError("Invalid document pipeline edge.")
        if component.get("parent_id") and component["parent_id"] not in components:
            raise ValueError("Invalid document pipeline parent.")
        cls = component_class(name)
        if not isinstance(cls, type) or not issubclass(cls, ComponentBase):
            raise ValueError("Unsupported document pipeline component.")
        param = component_class(name + "Param")()
        param.update({**params, "custom_header": None})
        param.check()
        references(params)

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(identifier: str) -> None:
        if identifier in visiting:
            raise ValueError("Document pipeline contains a nonterminating edge cycle.")
        if identifier in visited:
            return
        visiting.add(identifier)
        for edge in components[identifier].get("downstream", []):
            visit(edge)
        visiting.remove(identifier)
        visited.add(identifier)

    for identifier in components:
        visit(identifier)
