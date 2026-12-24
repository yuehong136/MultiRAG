"""A bounded score in body space, shared by library previews and the private MCP tool."""

from math import atan2, degrees, floor, hypot
from typing import Any, Literal

from pydantic import Field

from .anchors import ARM, LEGS, PROP, Strict, reach
from .engine.curves import evaluate, match_joins

Json = dict[str, Any]
Action = Literal["approach", "collect", "cross", "walk", "bow", "salute", "offer", "guard"]
WALK = {"walk", "cross", "approach"}
TABLE = {"approach", "collect", "cross"}
ACCENTS = {"look", "nod", "tilt", "twist", "lean", "bow", "pony", "silk", "gripL", "gripR", "wristL", "wristR", "rollL", "rollR", "orb"}
NEAR, SWING = 5, 14
LOCATORS = {"x": 370, "y": 1230, "z": 408}


class Accent(Strict):
    control: str
    frame: int
    value: int


class Shade(Strict):
    """How far one take leans away from the movement both takes share."""

    control: str
    frame: int
    by: int = Field(ge=-90, le=90)


class Score(Strict):
    action: Action
    travel_cm: int = Field(ge=24, le=118)
    beat: int = Field(ge=24, le=78)
    strength: int = Field(ge=55, le=120)
    lead: Literal["L", "R"]
    facing: int = Field(ge=-28, le=28)
    accents: list[Accent] = Field(max_length=10)


class Cue(Strict):
    """A director pin, kept outside model-generated arguments."""

    action: Action
    touch: int | None = Field(default=None, ge=0, le=143, exclude_if=lambda v: v is None)

    def check(self, frames: int, eligible: list[str]) -> None:
        if self.action not in eligible:
            raise ValueError("Unsupported action pin")
        if self.touch is not None:
            start = nearest((frames - 1) * 0.46) if self.action == "cross" else 0
            if self.action not in ("cross", "collect") or not start + 2 <= self.touch <= frames - 9:
                raise ValueError("Infeasible handoff time")


class Phrase(Strict):
    skill: str
    note: str
    score: Score


class Retime(Strict):
    skill: str
    note: str
    delay: int = Field(ge=-24, le=24)


def hand(take: Json) -> str:
    return "R" if take["prop"] == "right" else "L"


def prop_cues(take: Json) -> Json:
    """Aim from an upright eye line towards the prop at arrival. Stage +X is actor left."""
    old = take.get("contacts", {}).get("grasp")
    side = hand(take)
    if old and old["side"] == side:
        point = {k: old[k] for k in LOCATORS}
    else:
        point = {k: nearest(v * take["look"]["height"] / 100) for k, v in LOCATORS.items()}
        if side == "R":
            point["x"] *= -1
    x, y, z = (point[k] for k in ("x", "y", "z"))
    eye = 16.3 * take["look"]["height"]
    # Leave the eyes and upper spine room to finish the turn.
    yaw = nearest(degrees(atan2(x, max(1, z))) * 0.76)
    down = nearest(degrees(atan2(eye - y, max(1, hypot(x, z)))) * 0.8) - 3
    return {"target_mm": point, "look": max(-56, min(56, yaw)), "nod": max(-34, min(38, down))}


def adjustable(take: Json, allowed: set[str]) -> list[str]:
    from typing import get_args

    options = []
    for key in get_args(Action):
        if take.get("contacts", {}).get("clock") and (key in WALK or key in TABLE):
            continue
        required: set[str] = set()
        if key in WALK or key == "collect":
            required.update(LEGS)
        if key in TABLE:
            required.update(reach(hand(take)))
            if take["prop"] not in ("left", "right"):
                continue
        if key == "offer":
            required.update(reach(hand(take)) - PROP)
        if key in ("salute", "guard"):
            required.update(a + hand(take) for a in ARM)
        if key == "bow":
            required.add("bow")
        if required <= allowed and not (take.get("contacts", {}).get("grasp") and key in {"walk", "offer", "salute", "guard"}):
            options.append(key)
    return options


def nearest(x: float) -> int:
    return floor(x + 0.5)


def gesture(take: Json, score: Score, limits: dict[str, list[int]], cue: Cue | None = None, floor: Json | None = None) -> Json:
    """Anchor an arrival at stage zero. Author a stepped root and an independent arm performance.
    Footsteps already agreed with the director replace the ones this score would take, clearance included."""
    frames = take["frames"]
    action = score.action
    if not 36 <= frames <= 144 or action not in adjustable(take, set(limits)):
        raise ValueError("Unsupported phrase")
    if cue:
        cue.check(frames, [action])
    n = frames - 1
    side = hand(take)
    d = 1 if side == "L" else -1
    intensity = score.strength / 100
    rows: dict[str, dict[int, int]] = {}
    anchors = dict(take.get("contacts", {}))

    def set_key(name: str, frame: int, value: float) -> None:
        if name in limits:
            lo, hi = limits[name]
            rows.setdefault(name, {})[frame] = min(hi, max(lo, nearest(value)))

    def pose(frame: int, **items: float) -> None:
        for name, value in items.items():
            set_key(name, frame, value)

    def arm(s: str, frame: int, lift: float, opening: float, bend: float, roll: float = 0, grip: float = 28, pitch: float = 0, swivel: float = 0) -> None:
        for k, v in zip(ARM, (0, lift, opening, swivel, bend, roll, pitch, grip), strict=True):
            set_key(k + s, frame, v)

    beat = nearest(n * score.beat / 100)
    home = nearest(n * 0.46) if action == "cross" else n
    if action in WALK or action == "collect":
        walking = action in WALK
        distance = nearest(score.travel_cm * take["look"]["height"] / 100) if walking else 0
        # Unit stride stays shorter than half a leg. A final catch-up closes the stance.
        cycles = (2 if distance <= 44 else 3 if distance <= 83 else 4) if walking else 0
        if cycles and home < cycles * 4 + 2:
            cycles = max(2, (home - 2) // 4)
            distance = min(distance, 40 * (cycles - 1))
        ends = [nearest(i * home / cycles) for i in range(cycles + 1)] if cycles else [0]
        floor_row: Json = {"clearance": nearest(60 * intensity)}
        face = score.facing if action == "walk" else 0
        for s, sign in (("L", 1), ("R", -1)):
            ankle = sign * 164
            row = [{"start": 0, "end": frames, "x": ankle, "z": 34 - distance * 10, "yaw": 0}]
            for j in range(cycles):
                if (j % 2 == 0) != (s == score.lead):
                    continue
                row[-1]["end"] = ends[j] + 1
                row.append({"start": ends[j + 1] - 1, "end": frames, "x": ankle, "z": 34 - nearest(distance * 10 * max(0, cycles - 2 - j) / (cycles - 1)), "yaw": face if j >= cycles - 2 else 0})
            floor_row[s] = row
            # These curves remain usable if the director releases the floor IK.
            for k, v in zip(("stride", "knee", "heel", "stance"), (0, 4, 0, 4), strict=True):
                set_key(k + s, 0, v)
            arm(s, 0, -6, 10, 17)
        if floor is not None:
            if any(floor[s] != floor_row[s] for s in ("L", "R")):
                raise ValueError("Different footsteps")
            floor_row = floor
        anchors.update(version="contacts/1", floor=floor_row)
        pose(0, turn=0, shift=0, rise=-1, depth=-distance, bow=3, twist=0, lean=0, look=0, nod=6, tilt=0)
        for i, (a, b) in enumerate(zip(ends, ends[1:], strict=False)):
            moving = score.lead if i % 2 == 0 else ("R" if score.lead == "L" else "L")
            sign = 1 if moving == "L" else -1
            mid = (a + b) // 2
            tail = i == cycles - 1
            pose(
                mid,
                shift=-sign * 4,
                rise=-2,
                depth=-distance * (1 - (i + 0.5) / cycles),
                turn=face * i / cycles - sign * 4,
                lean=-sign * 2,
                twist=sign * 6,
                bow=5,
                nod=3,
                pony=sign * 7,
                silk=-sign * 12,
            )
            pose(b, shift=0, rise=-1 if tail else -3, depth=-distance * (1 - (i + 1) / cycles), turn=face * (i + 1) / cycles, lean=0, twist=0 if tail else sign * 4, bow=3, nod=6, pony=0, silk=0)
            for s in ("L", "R"):
                swing = 1 if moving == s else -1
                arm(s, mid, -6 - swing * 11 * intensity, 10, 20 - 4 * swing)
                arm(s, b, -6 if tail else -6 - swing * 7, 10, 17)
                for f, v in ((mid, 17 if swing > 0 else -6), (b, 0 if tail else swing * 12)):
                    set_key("stride" + s, f, v)
                    set_key("knee" + s, f, 32 if f == mid and swing > 0 else 7)
        if action in TABLE:
            pose(0, orbX=0, orbZ=0, float=0, orb=0)
            gaze = prop_cues(take)
            pos = {**gaze["target_mm"], "side": side}
            if walking:
                pose(nearest(home * 0.64), look=gaze["look"] * 0.32)
            pose(home if walking else 0, look=gaze["look"], nod=gaze["nod"], kneeL=7, kneeR=7)
            if action == "approach":
                anchors["grasp"] = {**pos, "start": frames, "touch": frames, "lift": frames, "end": frames}
    elif floor is not None and anchors.get("floor") != floor:
        raise ValueError("Different footsteps")
    if action in ("collect", "cross"):
        a = home if action == "cross" else 0
        span = n - a
        t = cue.touch if cue and cue.touch is not None else a + nearest(span * min(0.67, max(0.24, score.beat / 100)))
        start = max(a + 1, t - 8)
        lift = t + min(5, max(2, span // 16))
        end = min(n - 1, lift + 10)
        anchors["grasp"] = {**pos, "start": start, "touch": t, "lift": lift, "end": end}
        pose(start, look=gaze["look"] - d * 4, nod=gaze["nod"], bow=7, twist=4 * d, turn=0)
        pose(t, look=gaze["look"] - d * 9, nod=gaze["nod"] - 4, bow=12, lean=d * 3, twist=d * 5, turn=d * 4)
        pose(lift, look=gaze["look"] - d * 9, nod=gaze["nod"] - 4, bow=11)
        pose(end, nod=-4, look=6 * d, bow=0, twist=-3 * d, lean=0, turn=score.facing, orb=42)
        pose(n, nod=-1, look=0, orb=54)
        arm(side, a, -6, 10, 17)
        arm(side, start, 7, 17, 36, 56, 19, 4, -8)
        arm(side, t, 18, 15, 48, 100, 11, 10, -8)
        arm(side, lift, 20, 16, 49, 100, 26, 10, -9)
        arm(side, end, 28 + 5 * intensity, 24, 68, 100, 25, -25, 7)
        arm(side, n, 29 + 5 * intensity, 24, 73, 100, 18, -31, 5)
    elif action not in WALK:
        pose(0, nod=3, lean=0, twist=0, bow=2, look=0)
        pose(beat, nod=5, twist=score.facing, look=score.facing / 2)
        pose(n, nod=1, lean=0, twist=0, look=0, bow=2)
        if action == "bow":
            pose(beat, bow=31 * intensity, nod=21, lean=-2)
        else:
            for s in ("L", "R") if action == "guard" else (side,):
                arm(s, 0, -5, 11, 15)
                arm(s, beat // 2, 4, 20, 43, 30, 25)
                if action == "salute":
                    arm(s, beat, 32 * intensity, 56, 115, -19, 9, -12, -32)
                elif action == "guard":
                    arm(s, beat, 29 * intensity, 19, 107, 2, 86, 3, -24)
                else:
                    arm(s, beat, 31 * intensity, 38, 76, 84, 10, 3)
                arm(s, n, -4, 13, 21)
    for item in score.accents:
        if item.control not in ACCENTS or item.control not in limits or not 0 <= item.frame <= n or not limits[item.control][0] <= item.value <= limits[item.control][1]:
            raise ValueError("Unauthorized accent")
        set_key(item.control, item.frame, item.value)
    curves = {k: [{"frame": f, "value": v, "ease": "smooth"} for f, v in sorted(track.items())] for k, track in rows.items()}
    return {"tracks": curves, **({"contacts": anchors} if anchors else {})}


def shade(take: Json, tracks: Json, shades: list[Shade], limits: dict[str, list[int]], rest: Json) -> Json:
    """Act on top of a finished movement. The first and last pose belong to the cut.
    A beat swells and fades over the keys around it, however dense they are, so no joint has to jump."""
    n = take["frames"] - 1
    whole = {**take, "tracks": {**take["tracks"], **tracks}, "pickups": [{**p, "tracks": {k: v for k, v in p["tracks"].items() if k not in tracks}} for p in take.get("pickups", [])]}
    lanes: dict[str, list[Shade]] = {}
    for item in shades:
        if item.control not in ACCENTS or item.control not in limits or not NEAR <= item.frame <= n - NEAR:
            raise ValueError("Unauthorized accent")
        lanes.setdefault(item.control, []).append(item)
    rows = {}
    for name, items in lanes.items():
        # Local edits of the lane become part of the whole curve.
        keys = {k["frame"]: k["ease"] for k in whole["tracks"].get(name, [])}
        for p in whole["pickups"]:
            if name in p["tracks"]:
                keys |= {p["start"]: "smooth", p["end"] - 1: "smooth", **{k["frame"]: k["ease"] for k in p["tracks"][name]}}
        beats = []
        for item in items:
            at = min((f for f in keys if NEAR <= f <= n - NEAR), key=lambda f: (abs(f - item.frame), f), default=item.frame)
            at = at if abs(at - item.frame) <= NEAR else item.frame
            first, last = max(0, at - SWING), min(n, at + SWING)
            for f in (first, at, last):
                if f not in keys and (f == at or all(abs(f - k) >= NEAR for k in keys)):
                    ease = keys[max(earlier)] if (earlier := [k for k in keys if k < f]) else "smooth"
                    keys[f] = "smooth" if ease == "hold" else ease
            beats.append((first, at, last, item.by))
        low, high = limits[name]
        row = []
        for f in sorted(keys):
            value = evaluate(whole, f, rest)[name]
            for first, at, last, by in beats:
                if first < f < last:
                    t = (f - first) / (at - first) if f <= at else (last - f) / (last - at)
                    value += by * t * t * (3 - 2 * t)
            row.append({"frame": f, "value": max(low, min(high, nearest(value))), "ease": keys[f]})
        rows[name] = row
    return {**tracks, **rows}


def retime(take: Json, delay: int, window: Json, limits: dict[str, list[int]], rest: Json) -> Json:
    g = take["contacts"]["grasp"]
    side = g["side"]
    lo, hi = window["start"], window["end"] - 1
    a, t, lift, b = (g[k] for k in ("start", "touch", "lift", "end"))
    if not delay or not (lo <= a < t + delay < lift + delay < b <= hi and a < t < lift < b):
        raise ValueError("Grip would leave the selection")
    if not reach(side) - PROP <= set(limits):
        raise ValueError("Locked hand")
    # Resample at integer ticks and leave the original curves intact. Preserve both joins.
    changes: Json = {}
    for f in range(lo, hi + 1):
        if f < t + delay:
            src = lo + (f - lo) * (t - lo) / (t + delay - lo)
        elif f <= lift + delay:
            src = f - delay
        else:
            src = hi - (hi - f) * (hi - lift) / (hi - lift - delay)
        pose = evaluate(take, src, rest)
        for k in ARM:
            name = k + side
            if name in take["tracks"] or any(name in p["tracks"] for p in take.get("pickups", [])):
                changes.setdefault(name, []).append({"frame": f, "value": nearest(pose[name]), "ease": "linear"})
    return {"tracks": match_joins(take, window, changes, rest), "window": window, "contacts": {**take["contacts"], "grasp": {**g, "touch": t + delay, "lift": lift + delay}}}
