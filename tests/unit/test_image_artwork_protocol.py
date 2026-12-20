"""Executable examples for the proposed phase-two wire format. No live routes or storage."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[2] / "docs" / "image-studio"
SCHEMA = json.loads((ROOT / "version-v1.schema.json").read_text())
VERSIONS = json.loads((ROOT / "versions.example.json").read_text())
VERSION = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
CONTEXT = Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": "#/$defs/context"})
COMPOSE = Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": "#/$defs/compose"})


def test_artwork_example_keeps_branches_separate_from_reference_and_file_order() -> None:
    Draft202012Validator.check_schema(SCHEMA)
    seen: dict[str, Any] = {}
    outputs: set[tuple[str, int]] = set()
    for row in VERSIONS:
        VERSION.validate(row)
        version = row["version_id"]
        assert version not in seen
        if row["batch_id"]:
            key = row["batch_id"], row["output_index"]
            assert key not in outputs
            outputs.add(key)
            CONTEXT.validate({k: row[k] for k in ("schema_version", "operation", "artwork_id", "parent_version_id", "inputs")})
        if parent := row["parent_version_id"]:
            assert seen[parent]["artwork_id"] == row["artwork_id"]
            if row["operation"] != "compose":
                assert row["inputs"][0]["version_id"] == parent
        for source in row["inputs"]:
            assert seen[source["version_id"]]["output"]["file_id"] == source["file_id"]
        seen[version] = row
    a, b, c, d, split, composed = VERSIONS
    assert a["batch_id"] == b["batch_id"]
    assert a["version_id"] == c["inputs"][1]["version_id"]
    assert b["version_id"] == c["parent_version_id"] == d["parent_version_id"]
    assert split["parent_version_id"] == c["version_id"]
    assert composed["parent_version_id"] == split["version_id"] and composed["batch_id"] is None
    before, after = (v["output"]["layers"] for v in (split, composed))
    assert [(item["layer_id"], item["source_file_id"]) for item in before] == [(item["layer_id"], item["source_file_id"]) for item in after]
    assert before[-1]["mode"] == "raster" and after[-1]["mode"] == "text"
    canvas = split["output"]["canvas"]
    assert [item["z_index"] for item in before] == [0, 1, 2]
    assert before[0]["bounds"] == [0, 0, canvas["width"], canvas["height"]]
    for item in before:
        left, top, right, bottom = item["bounds"]
        assert 0 <= left < right <= canvas["width"]
        assert 0 <= top < bottom <= canvas["height"]


def test_documented_mask_command_matches_the_version_and_input_contract() -> None:
    snippet = (ROOT / "PROTOCOL.md").read_text().split("```json\n", 1)[1].split("\n```", 1)[0]
    body = json.loads(snippet)
    context = body["artwork_context"]
    CONTEXT.validate(context)
    expected = VERSIONS[2]
    assert context == {field: expected[field] for field in context}
    assert body["image_ids"] == [item["file_id"] for item in context["inputs"]]
    assert body["mask_file_id"] == expected["mask_file_id"]
    for change in (
        {"artwork_id": None},
        {"operation": "split"},
        {"operation": "generate"},
        {"operation": "compose"},
        {"inputs": []},
        {"inputs": list(reversed(context["inputs"]))},
        {"inputs": [dict(context["inputs"][0], version_id=None)]},
        {"model_id": body["model_id"]},
    ):
        assert not CONTEXT.is_valid({**context, **change})
    assert CONTEXT.is_valid(dict(context, artwork_id=None, parent_version_id=None, operation="generate", inputs=[]))


def test_compose_is_a_standalone_command_with_no_paid_parameters() -> None:
    command = {field: VERSIONS[-1][field] for field in ("parent_version_id", "operation", "output")}
    command["request_id"] = "studio-compose-example-01"
    COMPOSE.validate(command)
    for change in ({"parent_version_id": None}, {"output": VERSIONS[0]["output"]}, {"request_id": "short"}, {"params": {}}, {"batch_id": None}, {"operation": "split"}):
        assert not COMPOSE.is_valid({**command, **change})
    moved_base = deepcopy(command)
    moved_base["output"]["layers"][0]["transform"]["dx"] = 1
    assert not COMPOSE.is_valid(moved_base)


def test_compose_preserves_the_parent_sources_even_when_reordered() -> None:
    """Reference checks for invariants that cannot be expressed by a single JSON Schema."""
    parent = VERSIONS[4]
    child = deepcopy(VERSIONS[5])

    def identities(output: dict[str, Any]) -> dict[str, Any]:
        return {row["layer_id"]: (row["source_file_id"], row["source_width"], row["source_height"], row["bounds"], row["z_index"] == 0) for row in output["layers"]}

    def matches_parent(row: dict[str, Any]) -> bool:
        VERSION.validate(row)
        output = row["output"]
        layers = output["layers"]
        return (
            row["artwork_id"] == parent["artwork_id"]
            and row["parent_version_id"] == parent["version_id"]
            and output["canvas"] == parent["output"]["canvas"]
            and len({layer["z_index"] for layer in layers}) == len(layers) == len(identities(output))
            and identities(output) == identities(parent["output"])
        )

    base, cup, title = child["output"]["layers"]
    cup["z_index"], title["z_index"] = 2, 1
    cup["visible"] = False
    title["transform"]["dx"] = 12
    child["output"]["layers"] = [title, base, cup]
    assert matches_parent(child)
    assert not matches_parent(dict(child, parent_version_id=VERSIONS[2]["version_id"]))
    assert not matches_parent(dict(child, artwork_id="b" * 32))
    wrong_canvas = deepcopy(child)
    wrong_canvas["output"]["canvas"]["width"] += 1
    assert not matches_parent(wrong_canvas)
    for change in ({"source_file_id": cup["source_file_id"]}, {"layer_id": cup["layer_id"]}, {"bounds": cup["bounds"]}, {"source_width": 800}, {"z_index": 2}):
        candidate = deepcopy(child)
        candidate["output"]["layers"][0].update(change)
        assert not matches_parent(candidate)


def test_artwork_schema_rejects_mixed_operations_and_provider_content() -> None:
    a, _, mask, _, split, composed = VERSIONS
    for record in (
        dict(a, schema_version=2),
        dict(a, provider_details={}),
        dict(a, parent_version_id=a["version_id"]),
        dict(mask, mask_file_id=None),
        dict(mask, inputs=list(reversed(mask["inputs"]))),
        dict(split, output_index=1),
        dict(split, inputs=mask["inputs"]),
        dict(split, output=a["output"]),
        dict(composed, batch_id=split["batch_id"]),
    ):
        assert not VERSION.is_valid(record)
    for changes in (
        {"z_index": 0},
        {"opacity": 2},
        {"bounds": [0, -1, 100, 200]},
        {"mode": "raster"},
        {"source_file_id": "https://invalid.example/image.png"},
        {"text": {**composed["output"]["layers"][-1]["text"], "font_key": "url(unknown)"}},
        {"text": {**composed["output"]["layers"][-1]["text"], "css": "*{}"}},
    ):
        candidate = deepcopy(composed)
        candidate["output"]["layers"][-1].update(changes)
        assert not VERSION.is_valid(candidate)


def test_artwork_incomplete_geometry_can_still_represent_a_single_output_group() -> None:
    split = VERSIONS[4]
    files = [layer["source_file_id"] for layer in split["output"]["layers"]]
    fallback = {"kind": "files", "file_ids": files, "reason": "missing_geometry"}
    VERSION.validate(dict(split, output=fallback))
    assert not VERSION.is_valid(dict(split, output={**fallback, "file_ids": files * 2}))
