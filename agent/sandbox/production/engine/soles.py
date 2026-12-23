"""Use skinned foot geometry for rest height. Measure surface contact after Blender evaluates the animation."""

from collections.abc import Callable
from typing import Any

import numpy as np

Json = dict[str, Any]


class Soles:
    def __init__(self, arm: Any, take: Json) -> None:
        self.points: dict[str, list[tuple[Any, np.ndarray]]] = {"L": [], "R": []}
        self.bias: dict[str, float] = {}
        self.first: dict[str, tuple[int, np.ndarray]] = {}
        self.readings: Json = {}
        self.floor = take.get("contacts", {}).get("floor")
        if not self.floor:
            return
        for side, foot in (("L", "Left"), ("R", "Right")):
            lowest = float("inf")
            candidates = []
            for mesh in arm.children:
                if mesh.type != "MESH" or mesh.hide_render:
                    continue
                groups = {v.index for v in mesh.vertex_groups if v.name in (foot + "Foot", foot + "ToeBase")}
                if not groups:
                    continue
                # The approved GLB contract uses untransformed rest vertices. No material or character names.
                rows = [(v.index, v.co.z) for v in mesh.data.vertices if sum(g.weight for g in v.groups if g.group in groups) >= 0.85]
                if rows:
                    lowest = min(lowest, min(z for _, z in rows))
                    candidates.append((mesh, rows))
            if not candidates:
                # Imported skeletal profiles without weighted shoes still get ankle IK, never a synthetic surface report.
                self.bias[side] = 0.004 * take["look"]["height"] / 100
                continue
            self.bias[side] = -lowest
            for mesh, rows in candidates:
                indices = [i for i, z in rows if z <= lowest + 0.003]
                if indices:
                    self.points[side].append((mesh, np.asarray(indices, dtype=np.int32)))

    def observe(self, frame: int, tick: int, vertices: Callable[[Any], np.ndarray]) -> None:
        if not self.floor:
            return
        for side, rows in self.points.items():
            if not rows:
                continue
            support = next((p for p in self.floor[side] if p["start"] <= tick < p["end"]), None)
            if not support:
                continue
            surface = np.concatenate([vertices(obj)[idx] for obj, idx in rows])
            # A cropped shot may begin partway through a plant or skip a complete swing.
            if side not in self.first or self.first[side][0] != support["start"]:
                self.first[side] = (support["start"], surface[:, :2].copy())
            z = float(surface[:, 2].min()) * 1000
            xy = float(np.linalg.norm(surface[:, :2] - self.first[side][1], axis=1).max()) * 1000
            data = self.readings.setdefault(side, {"points": len(surface), "samples": 0, "height_mm": 0.0, "height_frame": frame, "slide_mm": 0.0, "slide_frame": frame})
            data["samples"] += 1
            if abs(z) > abs(data["height_mm"]):
                data.update(height_mm=z, height_frame=frame)
            if xy > data["slide_mm"]:
                data.update(slide_mm=xy, slide_frame=frame)

    def report(self) -> Json:
        return {side: {k: round(v, 5) if k.endswith("_mm") else v for k, v in row.items()} for side, row in self.readings.items()}
