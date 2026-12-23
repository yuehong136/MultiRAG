"""Same shot-local clock for MCP previews, renderer and scoped agent guidance."""

from math import floor
from typing import Any

Json = dict[str, Any]


def sample(row: list[Json], frame: float) -> float:
    if frame <= row[0]["frame"]:
        return float(row[0]["value"])
    for a, b in zip(row, row[1:], strict=False):
        if frame < b["frame"]:
            t = (frame - a["frame"]) / (b["frame"] - a["frame"])
            if a["ease"] == "smooth":
                t = t**2 * (3 - 2 * t)
            if a["ease"] == "hold":
                t = 0.0
            return float(a["value"] + (b["value"] - a["value"]) * t)
    return float(row[-1]["value"])


def evaluate(take: Json, frame: float, rest: Json) -> Json:
    tracks = dict(take["tracks"])
    for pickup in take.get("pickups", []):
        if pickup["start"] <= frame < pickup["end"]:
            tracks.update(pickup["tracks"])
    return {**rest, **{k: sample(row, frame) for k, row in tracks.items()}}


def joins(take: Json, window: Json | None) -> list[int]:
    if window is None or window["end"] - window["start"] < 3:
        return []
    return [f for f in (window["start"], window["end"] - 1) if 0 < f < take["frames"] - 1]


def pose_at(take: Json, frame: int, rest: Json) -> dict[str, int]:
    # Control keys are integers. Mirror the editor's Math.round, including negative halves.
    return {k: floor(v + 0.5) for k, v in evaluate(take, frame, rest).items()}


def match_joins(take: Json, window: Json | None, changes: Json, rest: Json) -> Json:
    """Preserve the pre-edit pose at every cut into a continuing curve.

    Only agent-generated local intervals are anchored. Manual keys, whole shots,
    and deliberate single- or two-frame adjustments are left as authored.
    """
    edges = joins(take, window)
    if not edges:
        return changes
    poses = {f: pose_at(take, f, rest) for f in edges}
    matched: Json = {}
    for k, row in changes.items():
        keys = {v["frame"]: v for v in row}
        for f, p in poses.items():
            keys[f] = {"frame": f, "value": p[k], "ease": keys.get(f, {}).get("ease", "smooth")}
        matched[k] = [keys[f] for f in sorted(keys)]
    return matched
