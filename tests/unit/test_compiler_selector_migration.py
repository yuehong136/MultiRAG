"""An upgrade must never infer a first group from an ambiguous selection."""

from copy import deepcopy
from typing import Any

import pytest

from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.utils.compiler_selector import GROUP_FIELD, compiler_selection, validate_compiler_selectors
from api.utils.document_pipeline_validation import merge_pipeline_parameters, pipeline_with_parameters
from scripts.migrate_compiler_selectors import OLD, Blocked, canvas_edits, override_edits


def _canvas(params: dict[str, Any]) -> dict[str, Any]:
    return {"components": {"C": {"obj": {"component_name": "Compiler", "params": params}}}, "graph": {"nodes": [{"id": "C", "data": {"label": "Compiler", "form": deepcopy(params)}}]}}


@pytest.mark.parametrize("groups", [["a"], ["a", "a", " a "], " a "])
def test_compiler_single_selection_migration(groups: object) -> None:
    raw = _canvas({OLD: groups})
    before = deepcopy(raw)
    nodes, edits = canvas_edits({"dsl": raw}, {"a"})
    assert nodes == {"C": True}
    assert edits == [(["dsl", "components", "C", "obj", "params"], "a"), (["dsl", "graph", "nodes", "0", "data", "form"], "a")]
    assert raw == before
    assert override_edits({GROUP_FIELD: ["a", "b"], "C": {OLD: groups}}, nodes, {"a"}) == [(["C"], "a")]
    raw.pop("graph")
    assert canvas_edits(raw, {"a"})[1] == [(["components", "C", "obj", "params"], "a")]


@pytest.mark.parametrize("params", [{OLD: ["a", "b"]}, {OLD: None}, {OLD: []}, {OLD: ["a", 1]}, {OLD: [" "]}, {OLD: ["foreign"]}, {OLD: ["a"], GROUP_FIELD: "a"}, {OLD: ["a"], "variant": "tree"}])
def test_compiler_conflict_is_not_consumed(params: dict[str, Any]) -> None:
    raw = _canvas(params)
    with pytest.raises(Blocked):
        canvas_edits(raw, {"a", "b"})
    with pytest.raises(ValueError, match="Compiler selection"):
        CanvasReplicaService.normalize_dsl(raw)
    with pytest.raises(ValueError, match="Compiler selection"):
        pipeline_with_parameters(_canvas({GROUP_FIELD: "a"}), {"C": params})


def test_compiler_mirror_identity_and_unrelated_nodes() -> None:
    raw = _canvas({OLD: ["a"]})
    raw["graph"]["nodes"][0]["data"]["form"] = {OLD: ["b"]}
    with pytest.raises(Blocked, match="differ"):
        canvas_edits(raw, {"a", "b"})
    raw["graph"]["nodes"][0]["id"] = "unknown"
    with pytest.raises(Blocked, match="mirror"):
        canvas_edits(raw, {"a", "b"})
    raw["components"]["C"]["obj"]["component_name"] = "Extractor"
    raw["graph"]["nodes"][0]["data"]["label"] = "Extractor"
    assert canvas_edits(raw, {"a"}) == ({"C": False}, [])
    assert override_edits({"C": {OLD: ["a", "b"]}}, {"C": False}, {"a"}) == []
    with pytest.raises(Blocked, match="unresolved"):
        override_edits({"C": {OLD: ["a"]}}, {}, {"a"})


def test_compiler_new_selection_replaces_the_whole_source() -> None:
    raw = _canvas({GROUP_FIELD: "a", "llm_id": "owned"})
    assert canvas_edits(raw, {"a"})[1] == []
    changed = {"compilation_template_id": "first"}
    expected = {**changed, "llm_id": "owned"}
    settings = merge_pipeline_parameters(raw, {"C": changed}, None)
    assert settings == {"C": expected}
    effective = pipeline_with_parameters(raw, settings)
    assert effective["components"]["C"]["obj"]["params"] == expected
    assert compiler_selection(expected).parameters() == changed
    assert raw["components"]["C"]["obj"]["params"][GROUP_FIELD] == "a"
    with pytest.raises(ValueError):
        validate_compiler_selectors(effective)
    with pytest.raises(ValueError):
        merge_pipeline_parameters(raw, {"C": {OLD: []}}, settings)
    assert CanvasReplicaService.normalize_dsl(_canvas(expected)) == _canvas(expected)
