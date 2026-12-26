"""An upstream success flag alone does not prove that a complete rig was read."""

from typing import Any

import pytest

from agent.sandbox.interchange.rig_check import BindingError, audit
from api.media import studio_scene_pack as pack
from api.media.studio_protocol import StudioError

Json = dict[str, Any]
PARTS = {str(i): {"vertices": 100_010 if i == 0 else 8} for i in range(17)}
MATRIX = {"matrix_armature_space": [[float(i == j) for j in range(4)] for i in range(4)]}


def batch(**options: Any) -> Json:
    names = options["mesh_names"]
    assert 1 <= len(names) <= 16
    values = []
    for name in names:
        vertices = PARTS[name]["vertices"]
        n = min(vertices, options["max_vertices_per_mesh"])
        values.append(
            {
                "mesh_name": name,
                "vertex_count": vertices,
                "scanned_vertex_count": n,
                "sampling": "vertex_index_prefix",
                "scan_complete": n == vertices,
                "weighted_scanned_vertices": n,
                "unweighted_scanned_vertices": 0,
                "invalid_assignment_count": 0,
                "maximum_influences": 2,
                "positive_assignment_count": n + 1,
                "weight_sum_min": 0.99999999,
                "weight_sum_max": 1.00000001,
            }
        )
    return {
        "success": True,
        "context": {
            "schema": "blender.armature-inspection.v1",
            "armature_name": options["armature_name"],
            "frame": 1,
            "bone_count": 1,
            "returned_bone_count": 1,
            "truncated": False,
            "bones": [{"bone_name": "base", "parent": None, "rest": MATRIX, "pose": MATRIX}],
            "mesh_weight_summaries": values,
        },
    }


def test_dense_mesh_prefix_is_not_full_coverage() -> None:
    result = audit(batch, "Pilot", {"base": None}, PARTS)
    assert result["batches"] == 2 and result["parts"] == 17
    assert result["vertices"] == 100_138 and result["scanned"] == 100_128 and result["max_influences"] == 2
    original = {"bones": 1, "vertices": 100_138, "parts": {"Body": 17}}
    take = pack.Take("job", "clip", "asset", {"frames": 40}, "movie", {}, {}, {"build_character": {"receipt": original}}, "rev")
    evidence = {**original, "parts": 17, "binding": result, "frames": 40, "weight_error": 0.0, "textures": {}}
    view = pack.check_binding(take, evidence)
    assert view["clip"] == "clip" and view["scanned"] < view["vertices"] and view["weight_error"] == result["weight_error"]
    for field in ("bones", "vertices", "parts", "frames"):
        with pytest.raises(StudioError, match="invalid_scene_bundle"):
            pack.check_binding(take, {**evidence, field: 0})


@pytest.mark.parametrize(
    "field,value",
    [
        ("unweighted_scanned_vertices", 1),
        ("weighted_scanned_vertices", 1),
        ("scanned_vertex_count", 1),
        ("invalid_assignment_count", 1),
        ("maximum_influences", 5),
        ("weight_sum_min", 0.9),
        ("weight_sum_max", float("nan")),
        ("positive_assignment_count", 0),
        ("mesh_name", "1"),
        ("scan_complete", True),
    ],
)
def test_reject_inconsistent_skin(field: str, value: Any) -> None:
    def changed(**kwargs: Any) -> Json:
        result = batch(**kwargs)
        result["context"]["mesh_weight_summaries"][0][field] = value
        return result

    with pytest.raises(BindingError):
        audit(changed, "Pilot", {"base": None}, PARTS)


@pytest.mark.parametrize("change", ["identity", "hierarchy", "pose", "truncated", "missing", "failure"])
def test_reject_invalid_or_incomplete_second_batch(change: str) -> None:
    def altered(**kwargs: Any) -> Json:
        result = batch(**kwargs)
        if len(kwargs["mesh_names"]) == 16:
            return result
        data = result["context"]
        match change:
            case "identity":
                data["armature_name"] = "another"
            case "hierarchy":
                data["bones"][0]["parent"] = "absent"
            case "pose":
                data["bones"][0]["pose"] = {"matrix_armature_space": []}
            case "truncated":
                data["truncated"] = True
            case "missing":
                data["mesh_weight_summaries"] = []
            case _:
                result["success"] = False
        return result

    with pytest.raises(BindingError):
        audit(altered, "Pilot", {"base": None}, PARTS)
