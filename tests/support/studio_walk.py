"""A computed walk in the shape the local walking model returns, for tests that must not load its weights."""

from itertools import pairwise
from math import hypot, pi, sin, sqrt
from typing import Any

from agent.sandbox.production.footsteps import beats
from agent.sandbox.production.phrases import SWING, Score
from api.media.studio_stops import GAZES
from api.media.studio_takes import WAYS

THIGH, SHIN, SOLE = 426.0, 416.0, 60.0


def said(take: dict[str, Any]) -> dict[str, Any]:
    """A given take the way a model answers it: names in place of signs, and the frame at which a push begins in place of its peak."""
    names = {pair: way for way, pair in WAYS.items()}
    [gaze] = [name for name, code in GAZES.items() if code == take.get("gaze")]
    accents = [{"way": names[a["control"], 1 if a["by"] > 0 else -1], "after": "start", "begins": a["frame"] - SWING, "degrees": abs(a["by"])} for a in take["accents"]]
    return {**take, "gaze": gaze, "accents": accents}


def knee(hip: tuple[float, float], ankle: tuple[float, float]) -> tuple[float, float]:
    """Bend forward, in the plane of the path."""
    dy, dz = ankle[0] - hip[0], ankle[1] - hip[1]
    reach = min(hypot(dy, dz), THIGH + SHIN - 1)
    along = (THIGH**2 - SHIN**2 + reach**2) / (2 * reach)
    out = sqrt(max(0.0, THIGH**2 - along**2))
    return hip[0] + along * dy / reach + out * dz / reach, hip[1] + along * dz / reach - out * dy / reach


def walk(request: dict[str, int]) -> dict[str, Any]:
    """The seed only sways the arms and the body, as a second sample of the same path does."""
    n, cm, seed = request["samples"], request["cm"], request["seed"]
    at = beats(n, cm)
    count = len(at) - 1
    step = cm * 10 / (count - 1)
    sway = 6 + seed % 7
    samples = []
    for f in range(n):
        foot = {"L": [SOLE, 0.0], "R": [SOLE, 0.0]}
        for j, (a, b) in enumerate(pairwise(at)):
            side = "R" if (j % 2 == 0) == bool(request["right"]) else "L"
            t = min(1.0, max(0.0, (f - a) / (b - a)))
            start, end = foot[side][1], step * min(count - 1, j + 1)
            foot[side] = [foot[side][0] + 70 * sin(pi * t), start + (end - start) * t * t * (3 - 2 * t)]
        z = (foot["L"][1] + foot["R"][1]) / 2
        x = sway * sin(2 * pi * f / n)
        row = [x, 915, z, x, 1395, z + sway, x, 1535, z + sway]
        for side, d in (("L", 1), ("R", -1)):
            y, far = foot[side]
            swing = (far - z) * -0.4 + sway
            bent = knee((855, z), (y, far))
            row += [x + d * 210, 1345, z, x + d * 239, 1075, z + 15 + swing, x + d * 239, 823, z + 64 + swing * 2]
            row += [x + d * 90, 855, z, d * 97, bent[0], bent[1], d * 101, y, far, d * 101, y - 39, far + 135]
        samples.append([round(v) for v in row])
    return {"version": "joints/1", "samples": samples}


def movement_schema() -> dict[str, Any]:
    """The arguments of a movement tool as its server lists them, with every reference resolved."""
    score = Score.model_json_schema()
    accents = score["properties"]["accents"]
    accents["items"] = score.pop("$defs")[accents["items"]["$ref"].rsplit("/", 1)[1]]
    return {"type": "object", "properties": {"skill": {"type": "string"}, "note": {"type": "string"}, "score": score}, "required": ["skill", "note", "score"], "additionalProperties": False}
