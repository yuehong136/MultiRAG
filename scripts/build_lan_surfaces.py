"""Build lan/2 from lan/1: the same figure, plus a flat sheet for each part that can wear a picture.

    uv run --no-sync python scripts/build_lan_surfaces.py

Positions, weights, joints and colours are copied unchanged. A tube is cut on its inner side, so only the
vertices along that cut are repeated. Coordinates sit on a 1/16384 grid to give the same bytes on every machine.
"""

import hashlib
import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

HOME = Path(__file__).resolve().parents[1] / "api/media/lan"
DTYPES = {5121: "u1", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
GAP = 0.008
# Rows from top to bottom, each from left to right as the viewer sees the figure. "Chest" is a stack of plates.
LAYOUT: dict[str, list[list[list[str]]]] = {
    "SilkBanner": [[["Scarf"]], [["Scarf"]]],
    "ArmorPlate": [[["RightArm", "RightForeArm"], ["Chest"], ["LeftArm", "LeftForeArm"]]],
    "JadePlate": [[["RightArm"]], [["LeftArm"]], [["RightForeArm"], ["LeftForeArm"]]],
}
# A paid repaint takes pictures of at most 3:1.
WIDEST = 3.0
Json = dict[str, Any]


@dataclass(slots=True)
class Strip:
    """A regular grid of vertices, or a tube when its columns close."""

    first: int
    columns: int
    rows: int
    tube: bool
    joint: str
    faces: np.ndarray  # rows of the index buffer
    u: np.ndarray  # metres per vertex, without the repeated column
    v: np.ndarray
    order: np.ndarray  # column after the cut
    width: float
    height: float
    far: float  # u of the repeated column
    level: float  # average height on the body

    @property
    def count(self) -> int:
        return self.columns * self.rows


def groups(faces: np.ndarray, count: int) -> list[np.ndarray]:
    parent = list(range(count))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a, b, c in faces.tolist():
        parent[find(b)] = find(a)
        parent[find(c)] = find(a)
    owner = np.array([find(i) for i in range(count)])
    return [np.flatnonzero(owner == k) for k in dict.fromkeys(owner.tolist())]


def measure(points: np.ndarray, faces: np.ndarray, members: np.ndarray, joint: str) -> Strip:
    first, count = int(members[0]), len(members)
    inside = np.flatnonzero(((faces >= first) & (faces < first + count)).all(axis=1))
    local = faces[inside] - first
    steps = np.bincount(np.abs(local - np.roll(local, 1, axis=1)).ravel())
    (columns,) = [k for k in range(2, len(steps)) if count % k == 0 and steps[k] > count / 2]
    rows = count // columns
    tube = len(inside) == 2 * columns * (rows - 1)
    if not tube and len(inside) != 2 * (columns - 1) * (rows - 1):
        raise ValueError("Not a regular strip")
    grid = points[members].reshape(rows, columns, 3)
    order = np.arange(columns)
    if tube:
        # Cut where the arm faces the body, so the front and the outer side stay whole.
        centre = grid.mean(axis=(0, 1))
        cut = int(np.argmin((grid.mean(axis=0) - centre) @ np.array([np.sign(centre[0]), 0, 1])))
        order = (order - cut) % columns
    unrolled = grid[:, np.argsort(order)]
    if tube:
        unrolled = np.concatenate([unrolled, unrolled[:, :1]], axis=1)
    across = np.concatenate([[0], np.cumsum(np.linalg.norm(np.diff(unrolled, axis=1), axis=2).mean(axis=0))])
    along = np.concatenate([[0], np.cumsum(np.linalg.norm(np.diff(unrolled, axis=0), axis=2).mean(axis=1))])
    a, b = np.meshgrid(across, along)
    if not tube and rows > columns:
        a, b = b, a  # a ribbon runs left to right
    # Left on the sheet is left for the viewer.
    if not tube and np.polyfit(a.ravel(), unrolled[..., 0].ravel(), 1)[0] < 0:
        a = a.max() - a
    # A limb hangs down the sheet. A plate stands upright.
    if tube and grid[0, :, 1].mean() < grid[-1, :, 1].mean():
        b = b.max() - b
    # A picture must not read backwards from outside a tube, or from the front of an open strip.
    lines = np.stack([np.diff(unrolled, axis=1)[:-1], np.diff(unrolled, axis=0)[:, :-1]])
    normal = np.cross(lines[0], lines[1])
    outward = unrolled[:-1, :-1] - unrolled[:-1, :-1].mean(axis=1, keepdims=True) if tube else np.array([0.0, 0.0, 1.0])
    turn = np.diff(a, axis=1)[:-1] * np.diff(b, axis=0)[:, :-1] - np.diff(b, axis=1)[:-1] * np.diff(a, axis=0)[:, :-1]
    if float(((normal * outward).sum(axis=2) * np.sign(turn)).sum()) > 0:
        if tube:
            a = a.max() - a
        else:
            b = b.max() - b
    back = np.argsort(np.argsort(order))
    return Strip(
        first,
        columns,
        rows,
        tube,
        joint,
        inside,
        a[:, :columns][:, back].ravel(),
        b[:, :columns][:, back].ravel(),
        order,
        float(a.max()),
        float(b.max()),
        float(a[0, -1]),
        float(grid[..., 1].mean()),
    )


def arrange(name: str, strips: list[Strip]) -> tuple[tuple[float, float], dict[int, tuple[float, float]], list[tuple[str, list[Strip]]]]:
    """Give every strip its corner in metres, and name the regions a person can pick."""
    left = dict(enumerate(strips))

    def take(joint: str) -> list[Strip]:
        wanted = [k for k, s in left.items() if s.joint == joint or (joint == "Chest" and s.joint.startswith("Spine"))]
        picked = sorted(wanted, key=lambda k: -left[k].level) if joint == "Chest" else wanted[:1]
        return [left.pop(k) for k in picked]

    table = [[[(joint, take(joint)) for joint in stack] for stack in row] for row in LAYOUT[name]]
    if left:
        raise ValueError("Strips without a place")
    corners: dict[int, tuple[float, float]] = {}
    regions = [cell for row in table for stack in row for cell in stack]
    y = 0.0
    lines = []
    for row in table:
        widths = [max(s.width for _, cell in stack for s in cell) for stack in row]
        heights = [sum(s.height + GAP for _, cell in stack for s in cell) - GAP for stack in row]
        x = 0.0
        placed = []
        for stack, width, height in zip(row, widths, heights, strict=True):
            top = y + (max(heights) - height) / 2
            for _, cell in stack:
                for s in cell:
                    placed.append((s, x + (width - s.width) / 2, top))
                    top += s.height + GAP
            x += width + GAP
        lines.append((x - GAP, placed))
        y += max(heights) + GAP
    # Whole millimetres, rounded up, so the recorded size is the exact scale and never wider than the limit.
    total = math.ceil(max(width for width, _ in lines) * 1000) / 1000
    height = math.ceil(max(y - GAP, total / WIDEST) * 1000) / 1000
    spare = (height - (y - GAP)) / len(lines)
    for i, (width, placed) in enumerate(lines):
        for s, px, py in placed:
            corners[s.first] = (px + (total - width) / 2, py + spare * (i + 0.5))
    return (total, height), corners, regions


def flatten(name: str, data: dict[str, np.ndarray], faces: np.ndarray, joints: list[str]) -> tuple[dict[str, np.ndarray], np.ndarray, Json]:
    points = data["POSITION"].astype(np.float64)
    faces = faces.astype(np.int64)
    strips = []
    for members in groups(faces, len(points)):
        share = np.bincount(data["JOINTS_0"][members].ravel(), data["WEIGHTS_0"][members].astype(np.float64).ravel(), len(joints))
        joint = joints[int(np.argmax(share))]
        strips.append(measure(points, faces, members, "Scarf" if joint.startswith("Scarf") else joint))
    (width, height), corners, regions = arrange(name, strips)
    size = [round(width * 1000), round(height * 1000)]
    uv = np.zeros((len(points), 2))
    source = [np.arange(len(points))]
    extra = []
    count = len(points)
    for s in strips:
        x, y = corners[s.first]
        uv[s.first : s.first + s.count] = np.stack([(x + s.u) / width, (y + s.v) / height], axis=1)
        if not s.tube:
            continue
        cut = s.first + int(np.argmin(s.order)) + np.arange(s.rows) * s.columns
        repeated = uv[cut].copy()
        repeated[:, 0] = (x + s.far) / width
        extra.append(repeated)
        source.append(cut)
        corner = faces[s.faces]
        column = s.order[(corner - s.first) % s.columns]
        crossing = (np.ptp(column, axis=1) > s.columns / 2)[:, None] & (column == 0)
        faces[s.faces] = np.where(crossing, count + (corner - s.first) // s.columns, corner)
        count += s.rows
    keep = np.concatenate(source)
    result = {key: values[keep] for key, values in data.items()}
    coordinates = np.round(np.concatenate([uv, *extra]) * 16384) / 16384
    if coordinates.min() < 0 or coordinates.max() > 1:
        raise ValueError("Outside the sheet")
    result["TEXCOORD_0"] = coordinates.astype("<f4")
    named = []
    for joint, cell in regions:
        box = [
            min(corners[s.first][0] for s in cell) / width,
            min(corners[s.first][1] for s in cell) / height,
            max(corners[s.first][0] + s.width for s in cell) / width,
            max(corners[s.first][1] + s.height for s in cell) / height,
        ]
        named.append({"joint": "Spine2" if joint == "Chest" else joint, "box": [round(v * 10000) for v in box]})
    return result, faces.astype("<u2"), {"size": size, "regions": named}


def build(raw: bytes) -> bytes:
    length = struct.unpack_from("<I", raw, 12)[0]
    doc = json.loads(raw[20 : 20 + length])
    binary = raw[28 + length :]

    def read(index: int) -> np.ndarray:
        accessor = doc["accessors"][index]
        view = doc["bufferViews"][accessor["bufferView"]]
        start = view.get("byteOffset", 0)
        return np.frombuffer(binary[start : start + view["byteLength"]], DTYPES[accessor["componentType"]]).reshape(accessor["count"], -1)

    joints = [doc["nodes"][i]["name"] for i in doc["skins"][0]["joints"]]
    accessors: list[Json] = []
    views: list[Json] = []
    out = bytearray()

    def write(values: np.ndarray, like: Json, target: int | None) -> int:
        out.extend(b"\0" * (-len(out) % 4))
        data = values.tobytes()
        views.append({"buffer": 0, "byteOffset": len(out), "byteLength": len(data), **({"target": target} if target else {})})
        out.extend(data)
        accessors.append({**{k: v for k, v in like.items() if k != "byteOffset"}, "bufferView": len(views) - 1, "count": len(values)})
        return len(accessors) - 1

    def like(index: int) -> tuple[Json, int | None]:
        accessor = doc["accessors"][index]
        return accessor, doc["bufferViews"][accessor["bufferView"]].get("target")

    for mesh in doc["meshes"]:
        (primitive,) = mesh["primitives"]
        old = primitive["attributes"]
        data = {key: read(i) for key, i in old.items()}
        faces = read(primitive["indices"])
        if mesh["name"] in LAYOUT:
            data, folded, sheet = flatten(mesh["name"], data, faces.reshape(-1, 3), joints)
            faces = folded.reshape(-1, 1)
            mesh["extras"] = {"surface": sheet}
        float2 = {"componentType": 5126, "type": "VEC2"}
        primitive["attributes"] = {key: write(values, *(like(old[key]) if key in old else (float2, 34962))) for key, values in data.items()}
        described, target = like(primitive["indices"])
        primitive["indices"] = write(faces, {**described, "componentType": 5123} if mesh["name"] in LAYOUT else described, target)
    for skin in doc["skins"]:
        skin["inverseBindMatrices"] = write(read(skin["inverseBindMatrices"]), *like(skin["inverseBindMatrices"]))
    out.extend(b"\0" * (-len(out) % 4))
    doc.update(accessors=accessors, bufferViews=views, buffers=[{"byteLength": len(out)}])
    doc["asset"]["generator"] = "Cairvo Studio · Lan 2"
    text = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
    text += b" " * (-len(text) % 4)
    return struct.pack("<4sIII4s", b"glTF", 2, 28 + len(text) + len(out), len(text), b"JSON") + text + struct.pack("<I4s", len(out), b"BIN\0") + bytes(out)


if __name__ == "__main__":
    model = build((HOME / "lan-1.glb").read_bytes())
    (HOME / "lan-2.glb").write_bytes(model)
    print(len(model), hashlib.sha256(model).hexdigest())
