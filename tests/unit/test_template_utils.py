"""Canvas template category and tool identity contracts."""

from pathlib import Path
from typing import Any

from api.db.template_utils import normalize_canvas_template_categories


def test_legacy_canvas_type_only():
    normalized = normalize_canvas_template_categories({"id": 1, "canvas_type": "Recommended"})

    assert normalized["canvas_type"] == "Recommended"
    assert normalized["canvas_types"] == ["Recommended"]


def test_canvas_types_only_drops_dirty_values():
    normalized = normalize_canvas_template_categories({"id": 1, "canvas_types": ["Recommended", "Agent", "Agent", "  ", 1, None]})

    assert normalized["canvas_type"] == "Recommended"
    assert normalized["canvas_types"] == ["Recommended", "Agent"]


def test_merges_legacy_and_new_field_legacy_first():
    normalized = normalize_canvas_template_categories({"id": 1, "canvas_type": "Marketing", "canvas_types": ["Recommended", "Marketing", "Agent"]})

    assert normalized["canvas_type"] == "Marketing"
    assert normalized["canvas_types"] == ["Marketing", "Recommended", "Agent"]


def test_no_valid_categories():
    normalized = normalize_canvas_template_categories({"id": 1, "canvas_type": "   ", "canvas_types": [None, 3, "  "]})

    assert normalized["canvas_type"] is None
    assert normalized["canvas_types"] == []


def test_original_payload_not_mutated():
    payload = {"id": 1, "canvas_type": "Agent"}

    normalize_canvas_template_categories(payload)

    assert payload == {"id": 1, "canvas_type": "Agent"}


def _tool_slots(owner: str, form: dict[str, Any]) -> list[tuple[str, str, str]]:
    slots = []
    for tool in form.get("tools", []):
        if tool["component_name"] == "Agent":
            slots.extend(_tool_slots(tool["id"], tool["params"]))
        else:
            slots.append((owner, tool["component_name"], tool["id"]))
    return slots


def test_builtin_tools_keep_the_same_identity_and_owner_in_both_dsl_views() -> None:
    from api.db.init_data import _read_graph_templates

    count = 0
    for template in _read_graph_templates(str(Path(__file__).resolve().parents[2] / "agent/templates")):
        dsl = template["dsl"]
        graph = [slot for node in dsl["graph"]["nodes"] for slot in _tool_slots(node["id"], node["data"].get("form", {}))]
        runtime = [slot for owner, component in dsl["components"].items() for slot in _tool_slots(owner, component["obj"]["params"])]
        assert sorted(graph) == sorted(runtime), template["id"]
        ids = [identifier for _, _, identifier in graph]
        assert len(ids) == len(set(ids)), template["id"]
        assert all(identifier.startswith(f"{kind}:") for _, kind, identifier in graph), template["id"]
        count += len(ids)
    assert count >= 21
