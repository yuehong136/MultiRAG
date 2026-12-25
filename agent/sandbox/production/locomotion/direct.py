"""Convert a generated lower and upper body performance to an editable, director-approved patch."""

from typing import Any

from ..anchors import LEGS
from ..engine.curves import sample
from ..footsteps import follows, paces, plan, stride
from ..phrases import PACE, WALK, Cue, Phrase, Score, adjustable, arrival, gesture, latest, nearest, paced, strides
from ..policy import digest
from ..retarget import Joints, compress, transfer
from .install import REV, SNAPSHOT, TAG, WEIGHTS

Json = dict[str, Any]


def length(frames: int, score: Score) -> int:
    return 1 + arrival(frames, score.action, score.arrive)


def soonest(take: Json, score: Score) -> int:
    """The model stands for a ninth of its clip before the first step and again after the last."""
    return max(paces(score.travel_cm) * 13, strides(nearest(score.travel_cm * take["look"]["height"] / 100)) * PACE)


def allowed(take: Json, limits: set[str]) -> list[str]:
    if not 60 <= take["frames"] <= 144 or not limits >= LEGS:
        return []
    return [k for k in adjustable(take, limits) if k in WALK]


def request(run: str, frames: int, score: Score) -> dict[str, int]:
    """The whole input of the sampler. The seed belongs to the job, so a continued job repeats its own sample."""
    return {"samples": nearest(length(frames, score) * 30 / 24), "cm": score.travel_cm, "right": int(score.lead == "R"), "seed": int(run[:8], 16) & 0x7FFFFFFF}


def path(take: Json, score: Score) -> tuple[str, int, int, int, int, int]:
    total = take["frames"]
    return score.lead, total, length(total, score), score.travel_cm, take["look"]["height"], score.facing if score.action == "walk" else 0


def agree(take: Json, score: Score) -> Json:
    paced(take["frames"], score, soonest(take, score))
    return plan(*path(take, score))


def keeps(take: Json, score: Score, floor: Json) -> bool:
    return follows(floor, *path(take, score))


def read(take: Json, score: Score, floor: Json) -> Score | None:
    """The same walk with the stop that these footsteps imply. Several fit, because the feet land before the body is still."""
    whole = score.model_copy(update={"arrive": None})
    if keeps(take, whole, floor):
        return whole

    def landed(steps: Json) -> int:
        return max(int(steps[side][-1]["start"]) for side in "LR")

    found = [s for a in range(soonest(take, score), latest(take["frames"], score.action) + 1) if keeps(take, s := score.model_copy(update={"arrive": a}), floor)]
    return min(found, key=lambda s: abs(landed(plan(*path(take, s))) - landed(floor)), default=None)


def config(spec: Json, choice: Phrase) -> dict[str, int]:
    score = choice.score
    src = spec["source"]
    if (
        spec["purpose"] != "plan"
        or spec.get("intent") != "locomotion"
        or spec.get("window")
        or choice.skill not in {m["name"] for m in spec["methods"]}
        or score.action not in allowed(src, set(spec["limits"]) - set(src["pins"]))
    ):
        raise ValueError("Wrong generation scope")
    if spec.get("cue"):
        Cue.model_validate(spec["cue"]).check(src["frames"], [score.action], score)
    paced(src["frames"], score, soonest(src, score))
    return request(spec["run"], src["frames"], score)


def adapt(take: Json, limits: dict[str, list[int]], score: Score, source: Joints, seed: int, cue: Cue | None = None, feet: Json | None = None) -> tuple[Json, Json]:
    """Footsteps agreed for two takes replace the measured ones. The sample must still be a grounded walk of its own."""
    total = take["frames"]
    height = take["look"]["height"]
    n = length(total, score)
    if len(source.samples) != nearest(n * 30 / 24):
        raise ValueError("Different clock")
    poses = source.fit(n)
    data, scale = transfer(poses, height)
    face = score.facing if score.action == "walk" else 0
    floor = stride(poses, scale, score.lead, total, score.travel_cm, height, face)
    if feet is not None:
        if not keeps(take, score, feet):
            raise ValueError("Different footsteps")
        floor = feet
    # Existing stage actions provide the pickup, final stance and explicit accent keys.
    # Kimodo owns the actual pelvis, torso, legs, shoulder and elbow motion during the walk.
    base = gesture(take, score, limits, cue)
    base["contacts"]["floor"] = floor
    distance = nearest(score.travel_cm * height / 100)
    depth = data[-1]["depth"]
    if depth < distance * 0.44 or depth > distance * 1.65:
        raise ValueError("Root disagrees with the path")
    keys = base["tracks"]
    for i, p in enumerate(data):
        t = i / (n - 1)
        p["depth"] = (p["depth"] / depth - 1) * distance
        p["rise"] -= 1
        p["turn"] += t * face
        for side in ("L", "R"):
            p["open" + side] = max(9.0, p["open" + side])
            p["swivel" + side] = min(32.0, max(-32.0, p["swivel" + side]))
        # Ease into the exact standing pose at the stop, preserving whatever follows it.
        w = max(0.0, 1 - (n - 1 - i) / max(5.0 if score.arrive is None else 12.0, 0.1 * n))
        w = w * w * (3 - 2 * w)
        for k in p.keys() & keys.keys():
            p[k] += w * (sample(keys[k], n - 1) - p[k])
    tracks, limited = compress(data, limits, 268)
    for name, row in tracks.items():
        keys[name] = row + [v for v in keys.get(name, []) if v["frame"] >= n]
    for item in score.accents:
        if item.control in tracks:
            k = item.control
            updates = {v["frame"]: v for v in keys[k]}
            updates[item.frame] = {"frame": item.frame, "value": item.value, "ease": "smooth"}
            keys[k] = [updates[f] for f in sorted(updates)]
    return base, {
        "name": TAG,
        "revision": REV,
        "snapshot": SNAPSHOT,
        "weights": WEIGHTS,
        "seed": seed,
        "fps": 30,
        "samples": len(source.samples),
        "frames": n,
        "landmarks": 17,
        "digest": digest(source.model_dump()),
        "limited": limited,
        "steps": len(floor["L"]) + len(floor["R"]) - 2,
    }
