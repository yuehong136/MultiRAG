"""Compare evaluated character and prop surfaces in world metres at each exported frame."""

from typing import Any

import bpy
import numpy as np
import supports
from mathutils.bvhtree import BVHTree


def triangles(mesh: Any) -> np.ndarray:
    indices = np.empty(3 * len(mesh.loop_triangles), dtype=np.int32)
    mesh.loop_triangles.foreach_get("vertices", indices)
    return indices.reshape((-1, 3))


def world(ob: Any) -> np.ndarray:
    points = np.empty(len(ob.data.vertices) * 3, dtype=np.float32)
    ob.data.vertices.foreach_get("co", points)
    m = np.asarray(ob.matrix_world, dtype=np.float32)
    return points.reshape((-1, 3)) @ m[:3, :3].T + m[:3, 3]


def scan_contacts(scene: Any, arm: Any, star: Any, take: dict[str, Any]) -> dict[str, Any]:
    """Report possible triangle intersections, including intentional contact. Do not change animation."""
    parts = [o for o in star.children if o.type == "MESH" and not o.hide_render]
    if not parts:
        if not take.get("contacts"):
            return {"frames": 0, "hits": []}
        feet: dict[str, Any] = {}
        for frame in range(scene.frame_start, scene.frame_end + 1):
            scene.frame_set(frame)
            supports.measure(feet, arm, take, frame - scene.frame_start)
        return {"frames": scene.frame_end - scene.frame_start + 1, "hits": [], "anchors": feet}
    skin = [o for o in scene.objects if o.type == "MESH" and not o.hide_render and any(m.type == "ARMATURE" and m.object == arm for m in o.modifiers)]
    if not skin:
        raise ValueError("Missing bound mesh")
    # Only the armature deformation and rigid child transforms vary in the approved scene.
    faces = {o.name: triangles(o.data) for o in skin + parts}
    offsets = np.cumsum([0, *(len(o.data.vertices) for o in parts[:-1])])
    indices = np.concatenate([faces[o.name] + n for o, n in zip(parts, offsets, strict=True)]).tolist()
    graph = bpy.context.evaluated_depsgraph_get()
    hits = []
    residuals: dict[str, Any] = {}
    for frame in range(scene.frame_start, scene.frame_end + 1):
        scene.frame_set(frame)
        if take.get("contacts"):
            supports.measure(residuals, arm, take, frame - scene.frame_start)
        vertices = np.concatenate([world(o.evaluated_get(graph)) for o in parts])
        low, high = vertices.min(axis=0) - 1e-6, vertices.max(axis=0) + 1e-6
        prop = None
        for mesh in skin:
            v = world(mesh.evaluated_get(graph))
            if (v.min(axis=0) > high).any() or (v.max(axis=0) < low).any():
                continue
            face = faces[mesh.name]
            points = v[face]
            # Include even long faces whose vertices are all outside the box.
            keep = (points.min(axis=1) <= high).all(axis=1) & (points.max(axis=1) >= low).all(axis=1)
            if not keep.any():
                continue
            if prop is None:
                prop = BVHTree.FromPolygons(vertices.tolist(), indices, all_triangles=True)
            selected, remap = np.unique(face[keep], return_inverse=True)
            surface = BVHTree.FromPolygons(v[selected].tolist(), remap.reshape((-1, 3)).tolist(), all_triangles=True)
            if prop.overlap(surface):
                hits.append(frame - scene.frame_start)
                break
    return {"frames": scene.frame_end - scene.frame_start + 1, "hits": hits, **({"anchors": residuals} if residuals else {})}
