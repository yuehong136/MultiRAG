"""Retarget measured Y-up joint positions to Studio's local controls, independently of renderer or source rig."""

from math import acos, asin, atan2, cos, degrees, dist, hypot, radians, sin
from statistics import median
from typing import Annotated, Any

from pydantic import Field

from .anchors import Strict
from .phrases import nearest

# Hips, neck, head, then shoulder socket, elbow, wrist, hip, knee, ankle, toe base (left then right).
# Positions in mm. No paths, bone expressions, meshes, animation files or material names.
Coordinate = Annotated[int, Field(ge=-12000, le=12000)]
Sample = Annotated[list[Coordinate], Field(min_length=51, max_length=51)]
Point = tuple[float, float, float]
Pose = list[Point]
Json = dict[str, Any]


class Joints(Strict):
    version: str = Field(pattern=r"^joints/1$")
    samples: list[Sample] = Field(min_length=2, max_length=180)

    def fit(self, frames: int) -> list[Pose]:
        if not 2 <= frames <= 144:
            raise ValueError("Invalid destination clock")
        poses = []
        for f in range(frames):
            clock = f * (len(self.samples) - 1) / (frames - 1)
            a = self.samples[int(clock)]
            b = self.samples[min(int(clock) + 1, len(self.samples) - 1)]
            row = [x + (y - x) * (clock - int(clock)) for x, y in zip(a, b, strict=True)]
            poses.append([(row[i], row[i + 1], row[i + 2]) for i in range(0, 51, 3)])
        return poses


def sub(a: Point, b: Point) -> Point:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def normalize(p: Point) -> Point:
    length = hypot(*p)
    if length < 2:
        raise ValueError("Degenerate bone")
    return p[0] / length, p[1] / length, p[2] / length


def flat(v: Point, yaw: float) -> Point:
    x, y, z = v
    return cos(yaw) * x - sin(yaw) * z, y, sin(yaw) * x + cos(yaw) * z


def pitch(v: Point, angle: float) -> Point:
    x, y, z = v
    return x, y * cos(angle) - z * sin(angle), y * sin(angle) + z * cos(angle)


def roll(v: Point, angle: float) -> Point:
    x, y, z = v
    return cos(angle) * x - sin(angle) * y, sin(angle) * x + cos(angle) * y, z


def angle(a: Point, b: Point) -> float:
    return acos(max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b, strict=True)))))


def turn(v: Point) -> float:
    if hypot(v[0], v[2]) < 18:
        raise ValueError("Degenerate transverse axis")
    return atan2(-v[2], v[0])


def body(frame: Pose) -> dict[str, float]:
    yaw = turn(sub(frame[6], frame[13]))
    shoulder = turn(sub(frame[3], frame[10]))
    chest = flat(sub(frame[3], frame[10]), yaw)
    spine = flat(normalize(sub(frame[1], frame[0])), shoulder)
    bow = atan2(spine[2], spine[1])
    lean = asin(spine[0])
    result = {"turn": degrees(yaw), "twist": degrees(atan2(-chest[2], chest[0])), "bow": degrees(bow), "lean": degrees(lean)}
    for i, side, d in ((3, "L", 1), (10, "R", -1)):

        def upper(v: Point) -> Point:
            return roll(pitch(flat(normalize(v), shoulder), -bow), lean)

        arm = upper(sub(frame[i + 1], frame[i]))
        fore = upper(sub(frame[i + 2], frame[i + 1]))
        opening = asin(arm[0])
        lift = atan2(arm[2], -arm[1]) if hypot(arm[1], arm[2]) > 0.025 else 0.0
        bend = angle(arm, fore)
        segment = roll(pitch(fore, lift), -opening)
        # Near a straight elbow the axial direction is unobservable, so fade it out.
        swivel = atan2(segment[0], segment[2]) * min(1.0, bend / radians(22))
        thigh = flat(normalize(sub(frame[i + 4], frame[i + 3])), yaw)
        shin = flat(normalize(sub(frame[i + 5], frame[i + 4])), yaw)
        foot = flat(normalize(sub(frame[i + 6], frame[i + 5])), yaw)
        result.update(
            {
                "lift" + side: degrees(lift),
                "open" + side: d * degrees(opening),
                "swivel" + side: d * degrees(swivel),
                "bend" + side: degrees(bend),
                "stride" + side: degrees(atan2(thigh[2], -thigh[1])),
                "stance" + side: 4 + d * degrees(asin(thigh[0])),
                "knee" + side: degrees(angle(thigh, shin)),
                "heel" + side: degrees(atan2(-foot[1], hypot(foot[2], foot[0]))) - 21,
            }
        )
    return result


def simplify(row: list[int], epsilon: float) -> list[Json]:
    if not row:
        raise ValueError("No movement")
    indices = {0}
    if max(row) != min(row):
        indices.add(len(row) - 1)
    segments = [(0, len(row) - 1)]
    while segments:
        a, b = segments.pop()
        if b - a < 2:
            continue
        slope = (row[b] - row[a]) / (b - a)
        error, i = max((abs(row[f] - row[a] - slope * (f - a)), f) for f in range(a + 1, b))
        if error > epsilon:
            indices.add(i)
            segments.extend([(a, i), (i, b)])
    return [{"frame": f, "value": row[f], "ease": "linear"} for f in sorted(indices)]


def compress(data: list[dict[str, float]], limits: dict[str, list[int]], budget: int) -> tuple[Json, list[str]]:
    keys = sorted(data[0].keys() & limits.keys())
    limited = []
    rows: dict[str, list[int]] = {}
    for k in keys:
        lo, hi = limits[k]
        row = [nearest(p[k]) for p in data]
        if min(row) < lo or max(row) > hi:
            if k in ("shift", "depth", "rise"):
                raise ValueError("Path outside the stage")
            limited.append(k)
        rows[k] = [max(lo, min(hi, v)) for v in row]
    for multiplier in (1, 1.35, 1.8, 2.5, 3, 4):
        tracks = {k: simplify(r, multiplier * (0.64 if k in ("shift", "depth", "rise") else 1.5)) for k, r in rows.items()}
        if tracks and sum(len(v) for v in tracks.values()) <= budget and max(len(v) for v in tracks.values()) <= 120:
            return tracks, limited
    raise ValueError("Motion too complex for editable controls")


def calibrate(poses: list[Pose], height: int) -> float:
    lengths: list[float] = []
    for p in poses:
        left, right = (dist(p[i], p[i + 1]) + dist(p[i + 1], p[i + 2]) for i in (6, 13))
        # Reject point clouds and bad mappings before converting them to animation.
        if min(left, right) < 300 or max(left, right) > 1900 or abs(left - right) > 0.22 * max(left, right) or dist(p[1], p[0]) < 100:
            raise ValueError("Unrecognized skeleton scale")
        lengths.extend((left, right))
    size = median(lengths)
    if any(abs(x - size) > size * 0.14 for x in lengths):
        raise ValueError("Inconsistent leg segments")
    return 840 * height / (size * 100)


def transfer(poses: list[Pose], height: int) -> tuple[list[dict[str, float]], float]:
    scale = calibrate(poses, height)
    origin = poses[0][0]
    result = []
    for p in poses:
        x, y, z = sub(p[0], origin)
        result.append({**body(p), "shift": x * scale / 10, "rise": y * scale / 10, "depth": z * scale / 10})
    return result, scale
