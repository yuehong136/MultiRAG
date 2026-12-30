"""Audit only the operator-built armature with DCC Buddy's bundled, read-only action."""

import math
from collections.abc import Callable
from importlib import import_module
from importlib.metadata import version
from itertools import batched
from typing import Any

Json = dict[str, Any]
TOOL = "blender_rigging__inspect_armature"
MESH_LIMIT = 16
VERTEX_LIMIT = 100_000


class BindingError(ValueError):
    """An incomplete or inconsistent scan cannot certify the source rig."""


def require(valid: bool) -> None:
    if not valid:
        raise BindingError("Invalid armature readback")


def count(value: Any) -> int:
    require(type(value) is int and value >= 0)
    return int(value)


def check_pose(data: Json, armature: str, parents: dict[str, str | None]) -> None:
    require(data["schema"] == "blender.armature-inspection.v1" and data["armature_name"] == armature and data["frame"] == 1)
    require(data["truncated"] is False and count(data["returned_bone_count"]) == count(data["bone_count"]) == len(parents))
    require(len(data["bones"]) == len(parents) and {b["bone_name"]: b["parent"] for b in data["bones"]} == parents)
    for bone in data["bones"]:
        for key in ("rest", "pose"):
            matrix = bone[key]["matrix_armature_space"]
            require(len(matrix) == 4 and all(len(row) == 4 and all(math.isfinite(x) for x in row) for row in matrix))


def audit(tool: Callable[..., Json], armature: str, parents: dict[str, str | None], parts: Json) -> Json:
    require(bool(parents) and bool(parts))
    scanned = total = assignments = influences = batches = 0
    worst = 0.0
    for names in batched(parts, MESH_LIMIT, strict=False):
        response = tool(armature_name=armature, mesh_names=list(names), max_bones=1024, max_vertices_per_mesh=VERTEX_LIMIT, include_constraints=False)
        require(response.get("success") is True)
        data = response["context"]
        check_pose(data, armature, parents)
        batch = data["mesh_weight_summaries"]
        require(len(batch) == len(names) and {v["mesh_name"] for v in batch} == set(names))
        batches += 1
        for item in batch:
            vertices = count(parts[item["mesh_name"]]["vertices"])
            n = count(item["scanned_vertex_count"])
            # The upstream tool reports a prefix on dense meshes. Keep the
            # exact coverage and independently verify every USD vertex.
            require(vertices == count(item["vertex_count"]) and 0 < n == min(vertices, VERTEX_LIMIT))
            require(item["scan_complete"] is (n == vertices) and item["sampling"] == "vertex_index_prefix")
            require(count(item["weighted_scanned_vertices"]) == n and count(item["unweighted_scanned_vertices"]) == count(item["invalid_assignment_count"]) == 0)
            maximum = count(item["maximum_influences"])
            used = count(item["positive_assignment_count"])
            require(1 <= maximum <= 4 and n + maximum - 1 <= used <= maximum * n)
            lo, hi = item["weight_sum_min"], item["weight_sum_max"]
            require(1 - 1e-4 < lo <= hi < 1 + 1e-4)
            worst = max(worst, abs(1 - lo), abs(1 - hi))
            influences = max(influences, maximum)
            scanned += n
            total += vertices
            assignments += used
    return {
        "tool": TOOL,
        "transport": "adapter-in-process",
        "batches": batches,
        "bones": len(parents),
        "parts": len(parts),
        "vertices": total,
        "scanned": scanned,
        "assignments": assignments,
        "max_influences": influences,
        "weight_error": worst,
    }


def inspect_binding(arm: Any, parts: Json) -> Json:
    # Resolve a single packaged action. Never discover local projects, open
    # a gateway or activate other DCC skills from the delivery directory.
    action = import_module("dcc_mcp_blender.skills.blender-rigging.scripts.inspect_armature")
    parents = {b.name: b.parent.name if b.parent else None for b in arm.data.bones}
    try:
        result = audit(action.main, arm.name, parents, parts)
    except (KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise BindingError("Incomplete armature receipt") from exc
    return {**result, "version": version("dcc-mcp-blender")}
