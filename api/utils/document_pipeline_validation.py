"""Validate the actual Graph component parameters without constructing a run."""

import copy
import re
from functools import cache
from typing import Any

from api.utils.compiler_selector import compiler_parameters, compiler_selection
from common.pdf_pages import normalize_pdf_pages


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
    if component == "Compiler":
        compiler_selection(current, required=False)
    if component == "Parser" and "setups" in current:
        setups = current.pop("setups")
        if not isinstance(setups, dict):
            raise ValueError("Parser setups must be an object.")
        current = {**setups, **current}
    if component == "Parser":
        for family, setup in current.items():
            if isinstance(setup, dict) and setup.get("pages") is not None:
                current[family] = {**setup, "pages": normalize_pdf_pages(setup["pages"])}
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


def merge_pipeline_parameters(dsl: dict[str, Any], patch: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    """A partial edit starts with the same top-level values the worker would use."""
    from api.utils.api_utils import deep_merge

    base = pipeline_defaults(dsl) if previous is None else dict(previous)
    changes = copy.deepcopy(patch)
    for key, values in patch.items():
        node = dsl["components"].get(key)
        if node is None:
            if ":" in key:
                raise ValueError("Unknown dataset pipeline component.")
            continue
        if not isinstance(values, dict):
            raise ValueError("Invalid dataset pipeline component parameters.")
        obj = node["obj"]
        component = obj["component_name"]
        if component == "Extractor" and "llm_id" in values and not isinstance(values["llm_id"], str):
            raise ValueError("Invalid extractor model reference.")
        changes[key] = pipeline_node_parameters(component, changes[key])
        if component == "Compiler":
            previous_params = base.get(key, {})
            if not isinstance(previous_params, dict):
                raise ValueError("Invalid stored compiler node.")
            base[key] = compiler_parameters(previous_params, changes.pop(key))
            continue
        if previous is None:
            continue
        stored = base.get(key, {})
        if not isinstance(stored, dict):
            raise ValueError("Invalid stored dataset pipeline component parameters.")
        saved = pipeline_node_parameters(component, stored)
        # Older datasets may not have captured this option. A present value,
        # even an empty object, already replaces its entire canvas counterpart.
        defaults = pipeline_node_parameters(component, obj["params"])
        for field in changes[key]:
            if field not in saved and field in defaults:
                saved[field] = defaults[field]
        base[key] = saved
    return deep_merge(base, changes)


def validate_document_node_patch(dsl: dict[str, Any], patch: dict[str, Any]) -> None:
    """Only component inputs exposed by the parser editor can be changed here."""
    from agent.component import component_class
    from core.flow.base import ProcessParamBase

    reserved = vars(ProcessParamBase()).keys()
    for key, values in patch.items():
        node = dsl["components"].get(key)
        if node is None or key in global_parser_keys() or not isinstance(values, dict) or not values:
            raise ValueError("Unknown or reserved pipeline component.")
        name = node["obj"]["component_name"]
        if name not in {"Parser", "TokenChunker", "TitleChunker", "Extractor", "Tokenizer"}:
            raise ValueError("Unsupported pipeline component.")
        param = component_class(name + "Param")()
        params = pipeline_node_parameters(name, values)
        if name == "Parser":
            editable = set(param.setups)
        else:
            editable = vars(param).keys() - reserved
            if name == "Extractor":
                editable.update({"system_prompt", "prompt", "maxTokensEnabled", "temperatureEnabled", "topPEnabled", "presencePenaltyEnabled", "frequencyPenaltyEnabled"})
        if not params or params.keys() - editable or any(field.startswith("_") for field in params):
            raise ValueError("Unknown or reserved pipeline parameter.")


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
        if obj["component_name"] == "Compiler":
            obj["params"] = compiler_parameters(obj["params"], copy.deepcopy(values))
        else:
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
