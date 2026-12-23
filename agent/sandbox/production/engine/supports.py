"""Two-link contact projection for the native rig in the viewer's Y-up metre space."""

from math import pi, sin, sqrt
from typing import Any

from mathutils import Quaternion, Vector

Json = dict[str, Any]
Y = Vector((0, 1, 0))
Z = Vector((0, 0, 1))
PALM = 0.148


def clock(data: Json, frame: int) -> int:
    return data["clock"]["ticks"][frame] if "clock" in data else frame


def smooth(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def support(floor: Json, side: str, f: int, height: float) -> tuple[Vector, float, bool]:
    row = floor[side]
    for j, a in enumerate(row):
        if f < a["end"]:
            return Vector((a["x"] / 1000, height, a["z"] / 1000)), a["yaw"], True
        b = row[j + 1]
        if f < b["start"]:
            t = (f - a["end"] + 1) / (b["start"] - a["end"] + 1)
            u = smooth(t)
            return (
                Vector(((a["x"] + (b["x"] - a["x"]) * u) / 1000, height + floor["clearance"] * sin(pi * t) ** 2 / 1000, (a["z"] + (b["z"] - a["z"]) * u) / 1000)),
                a["yaw"] + (b["yaw"] - a["yaw"]) * u,
                False,
            )
    raise ValueError("Missing plant")


def solve(rig: Any, chain: tuple[str, str, str], goal: Vector, pole: Vector, orientation: Quaternion) -> None:
    first, second, end = chain
    a, qa = rig.absolute(first)
    b, qb = rig.absolute(second)
    c, _ = rig.absolute(end)
    x, y = (b - a).length, (c - b).length
    d = goal - a
    if min(d.length, x, y) < 1e-6:
        return
    distance = max(abs(x - y) + 0.00001, min(x + y - 0.00001, d.length))
    d.normalize()
    along = (x * x - y * y + distance * distance) / (2 * distance)
    tangent = pole - d * d.dot(pole)
    if tangent.length < 1e-5:
        tangent = Y - d * d.y if abs(d.y) < 0.9 else Z - d * d.z
    axis = tangent.normalized() * sqrt(max(0, x * x - along * along))
    elbow = d * along + axis
    one = (b - a).rotation_difference(elbow) @ qa
    two = (c - b).rotation_difference(d * distance - elbow) @ qb
    rig.rot[first] = rig.absolute(rig.parents[first])[1].inverted() @ one
    rig.rot[second] = one.inverted() @ two
    rig.rot[end] = two.inverted() @ orientation


def pedestal(g: Json) -> Vector:
    return Vector((g["x"] / 1000, g["y"] / 1000, g["z"] / 1000))


def palm(rig: Any, key: str) -> Vector:
    return rig.absolute(key + "Index1")[0].lerp(rig.absolute(key + "Pinky1")[0], 0.42)


def apply(rig: Any, p: Json, frame: int) -> None:
    data = rig.take.get("contacts")
    if not data:
        return
    f = clock(data, frame)
    if floor := data.get("floor"):
        bias = 0.004 * rig.take["look"]["height"] / 100
        rig.offset.y = 0
        dy = bias + p["rise"] / 100
        placements = []
        for side, name in (("L", "Left"), ("R", "Right")):
            bones = (name + "UpLeg", name + "Leg", name + "Foot")
            target, yaw, _ = support(floor, side, f, rig.rest[bones[2]].y + bias)
            hip = rig.absolute(bones[0])[0]
            extent = rig.local[bones[1]].length + rig.local[bones[2]].length - 0.0015
            radius = extent**2 - (hip.x - target.x) ** 2 - (hip.z - target.z) ** 2
            dy = min(dy, target.y + sqrt(max(0, radius)) - hip.y)
            placements.append((bones, target, Quaternion(Y, yaw * pi / 180)))
        rig.offset.y = max(-0.23, dy)
        for bones, target, q in placements:
            solve(rig, bones, target, q @ Z, q)
    if g := data.get("grasp"):
        start, touch, lift, end = (g[k] for k in ("start", "touch", "lift", "end"))
        if not start < f < end:
            return
        weight = min(smooth((f - start) / (touch - start)), smooth((end - f) / (end - lift)))
        name = "Left" if g["side"] == "L" else "Right"
        wrist = name + "Hand"
        a = rig.absolute(name + "Arm")[0]
        b = rig.absolute(name + "ForeArm")[0]
        c, q = rig.absolute(wrist)
        goal = c + (pedestal(g) - Y * PALM - palm(rig, wrist)) * weight
        solve(rig, (name + "Arm", name + "ForeArm", wrist), goal, b - a, q)


def prop(rig: Any, p: Json, frame: int) -> Vector:
    data = rig.take["contacts"]
    g = data["grasp"]
    f = clock(data, frame)
    if f < g["lift"]:
        return pedestal(g)
    key = "LeftHand" if g["side"] == "L" else "RightHand"
    amount = smooth((f - g["lift"]) / (g["end"] - g["lift"])) if g["end"] else 1
    target = palm(rig, key) + Y * PALM + Vector((p["orbX"], p["float"], p["orbZ"])) * (amount / 100)
    return target


def measure(report: Json, arm: Any, take: Json, frame: int) -> None:
    """Read back actually evaluated joint heads, including native f-curves, in world millimetres."""
    data = take["contacts"]
    f = clock(data, frame)

    def point(name: str, rest: bool = False) -> Vector:
        value = arm.data.bones[name].head_local if rest else arm.pose.bones[name].head
        v = arm.matrix_world @ value
        return Vector((v.x, v.z, -v.y))

    def record(side: str, delta: float) -> None:
        row = report.setdefault(side, {"samples": 0, "max_mm": 0.0, "worst": frame})
        row["samples"] += 1
        if delta * 1000 > row["max_mm"]:
            row.update(max_mm=round(delta * 1000, 4), worst=frame)

    if floor := data.get("floor"):
        for side, name in (("L", "LeftFoot"), ("R", "RightFoot")):
            target, _, planted = support(floor, side, f, point(name, True).y + 0.004 * take["look"]["height"] / 100)
            if planted:
                record(side, (point(name) - target).length)
    if (g := data.get("grasp")) and g["start"] != g["end"] and g["touch"] <= f <= g["lift"]:
        key = "LeftHand" if g["side"] == "L" else "RightHand"
        anchor = point(key + "Index1").lerp(point(key + "Pinky1"), 0.42) + Y * PALM
        record("grasp", (anchor - pedestal(g)).length)
