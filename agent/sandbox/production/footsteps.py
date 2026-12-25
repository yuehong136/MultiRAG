"""Detect support from ankle speed and height. Output world anchors only for grounded movement."""

from math import atan2, degrees, dist, hypot
from statistics import median
from typing import Any

from .anchors import Floor
from .phrases import nearest
from .retarget import Pose, sub

Json = dict[str, Any]
REACH = 26


def phases(poses: list[Pose], scale: float) -> list[int] | None:
    n = len(poses)
    soles = [min(p[i][1] for p in poses) for i in (8, 15)]
    steps = []
    for f, p in enumerate(poses):
        heights = [(p[i][1] - sole) * scale for i, sole in zip((8, 15), soles, strict=True)]
        if min(heights) > 77 or (f in (0, n - 1) and max(heights) > 70):
            return None
        scores = []
        for i, y in zip((8, 15), heights, strict=True):
            a, b = poses[max(f - 1, 0)][i], poses[min(f + 1, n - 1)][i]
            scores.append(max(dist(a, b) * scale / 17, y / 24))
        if f in (0, n - 1) or max(scores) <= 1.0:
            steps.append(0)
        elif scores[0] > scores[1]:
            steps.append(1)
        else:
            steps.append(2)
    # Remove single-frame detector noise without inventing another footfall.
    for f in range(1, n - 1):
        if steps[f - 1] == steps[f + 1]:
            steps[f] = steps[f - 1]
    return steps


def spans(steps: list[int], side: int) -> list[tuple[int, int]]:
    intervals = []
    start = 0
    f = 0
    while f < len(steps):
        if steps[f] != side:
            f += 1
            continue
        a = f
        while f < len(steps) and steps[f] == side:
            f += 1
        if f - a >= 2:
            intervals.append((start, a))
            start = f
    return [*intervals, (start, len(steps))]


def detect(poses: list[Pose], scale: float) -> Json | None:
    steps = phases(poses, scale)
    if not steps:
        return None
    floor: Json = {}
    heights = []
    for side, k, i in ((1, "L", 8), (2, "R", 15)):
        track = []
        for a, b in spans(steps, side):
            x = median(p[i][0] for p in poses[a:b])
            z = median(p[i][2] for p in poses[a:b])
            if max(hypot(p[i][0] - x, p[i][2] - z) * scale for p in poses[a:b]) > 88:
                return None
            dx, _, dz = sub(poses[(a + b) // 2][i + 1], poses[(a + b) // 2][i])
            track.append({"start": a, "end": b, "x": nearest((x - poses[0][0][0]) * scale), "z": nearest((z - poses[0][0][2]) * scale + 45), "yaw": nearest(degrees(atan2(dx, dz)))})
        floor[k] = track
        ankle = [p[i][1] for p in poses]
        heights.append(max(ankle) - min(ankle))
    floor["clearance"] = max(15, min(180, nearest(max(heights) * scale)))
    try:
        return Floor.model_validate(floor).model_dump()
    except ValueError:
        return None


def paces(cm: int) -> int:
    return max(2, min(round((cm / 100) / 0.30) + 1, 5))


def beats(n: int, cm: int) -> list[int]:
    """Both feet are down at these frames. The generated body is constrained at the same moments."""
    count = paces(cm)
    first = max(2, round(0.11 * n))
    last = n - 1 - first
    return [round(first + (last - first) * i / count) for i in range(count + 1)]


def landings(cm: int, height: int, face: int, count: int) -> list[tuple[int, int]]:
    far = nearest(cm * height / 100) * 10
    return [(34 - nearest(far * max(0, count - 2 - j) / (count - 1)), face if j >= count - 2 else 0) for j in range(count)]


def standing(total: int, cm: int, height: int) -> Json:
    lateral = nearest(164 * height / 100)
    return {s: [{"start": 0, "end": total, "x": lateral * d, "z": 34 - nearest(cm * height / 100) * 10, "yaw": 0}] for s, d in (("L", 1), ("R", -1))}


def swinging(lead: str, j: int) -> str:
    return lead if j % 2 == 0 else "R" if lead == "L" else "L"


def plan(lead: str, total: int, n: int, cm: int, height: int, face: int) -> Json:
    """Footsteps in the rhythm of the walking model, agreed before any body is generated."""
    at = beats(n, cm)
    floor = standing(total, cm, height)
    for j, (a, b, (z, yaw)) in enumerate(zip(at, at[1:], landings(cm, height, face, len(at) - 1), strict=False)):
        row = floor[swinging(lead, j)]
        row[-1]["end"] = a + max(1, nearest((b - a) * 0.28))
        row.append({"start": b - nearest((b - a) * 0.12), "end": total, "x": row[0]["x"], "z": z, "yaw": yaw})
    floor["clearance"] = 80
    return Floor.model_validate(floor).model_dump()


def follows(floor: Json, lead: str, total: int, n: int, cm: int, height: int, face: int) -> bool:
    """Would the walking model lift and land the same feet in the same beats? Otherwise the body leans over a lifted foot."""
    at = beats(n, cm)
    want = standing(total, cm, height)
    if any({k: floor[s][0][k] for k in ("x", "z", "yaw")} != {k: want[s][0][k] for k in ("x", "z", "yaw")} or floor[s][-1]["end"] != total for s in "LR"):
        return False
    if len(floor["L"]) + len(floor["R"]) != len(at) + 1:
        return False
    used = {"L": 0, "R": 0}
    for j, (a, b, (z, yaw)) in enumerate(zip(at, at[1:], landings(cm, height, face, len(at) - 1), strict=False)):
        side = swinging(lead, j)
        used[side] += 1
        if used[side] >= len(floor[side]):
            return False
        off, on = floor[side][used[side] - 1 : used[side] + 1]
        if not a < off["end"] < on["start"] <= b or (on["x"], on["yaw"]) != (want[side][0]["x"], yaw) or abs(on["z"] - z) > (REACH if j < len(at) - 3 else 0):
            return False
    return True


def stride(poses: list[Pose], scale: float, lead: str, total: int, cm: int, height: int, face: int) -> Json:
    """Tighten double-support boundaries from the generated positions. Preserve prescribed landing marks."""
    if not phases(poses, scale):
        raise ValueError("Airborne walk")
    at = beats(len(poses), cm)
    count = len(at) - 1
    floor = standing(total, cm, height)
    peaks = []
    for j, (a, b, (center, yaw)) in enumerate(zip(at, at[1:], landings(cm, height, face, count), strict=False)):
        if b - a < 3:
            raise ValueError("Too short for a gait cycle")
        side = swinging(lead, j)
        i = 8 if side == "L" else 15
        feet = [p[i] for p in poses[a : b + 1]]
        peak = max(p[1] for p in feet) - min(feet[0][1], feet[-1][1])
        peaks.append(peak * scale)
        if (feet[-1][2] - feet[0][2]) * scale < min(60, cm * 2):
            raise ValueError("Missing stride")
        # The step-in and step-out are double support. Use the measured toe-off until the next landing.
        active = [f for f in range(1, len(feet) - 1) if dist(feet[f - 1], feet[f + 1]) * scale > 19 or (feet[f][1] - min(feet[0][1], feet[-1][1])) * scale > 20]
        u, v = (a + active[0], a + active[-1] + 1) if len(active) > 1 else (a + 1, b)
        floor[side][-1]["end"] = u
        fixed = floor[side][0]["x"]
        if j < count - 2:
            center += max(-REACH, min(REACH, nearest((feet[-1][2] - poses[-1][0][2]) * scale + 50 - center)))
        floor[side].append({"start": v, "end": total, "x": fixed, "z": center, "yaw": yaw})
    floor["clearance"] = min(116, max(32, nearest(median(peaks))))
    return Floor.model_validate(floor).model_dump()
