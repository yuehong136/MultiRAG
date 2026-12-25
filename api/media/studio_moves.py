"""Project motion shelf and read-only retargeting. Stored movements contain no URLs or renderer authority."""

from copy import deepcopy
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from agent.sandbox.production.anchors import LEGS, Contacts, reach
from agent.sandbox.production.engine.curves import evaluate, pose_at
from agent.sandbox.production.footsteps import detect
from agent.sandbox.production.phrases import OffPace, Score, gesture, nearest
from agent.sandbox.production.retarget import Joints, compress, transfer
from api.media.studio_blocking import BODY, CONTROLS, MAX_KEYS, REST, Keyframe, Performance, Pickup, Window, validate_tracks
from api.media.studio_script import Id, Name, Strict, StudioError

Json = dict[str, Any]
type Alignment = Literal["source", "start", "end"]

# Controls whose sign follows the side of the body.
SIDED = frozenset({"turn", "shift", "lean", "twist", "look", "tilt", "pony", "silk", "orbX", "orb"})
# What a take may write when it only takes over a part. The hand, its grip and the collarbone stay as directed.
ARMS = {"arm_" + s.lower(): frozenset(k + s for k in ("lift", "open", "swivel", "bend")) for s in "LR"}
PARTS = {**ARMS, "upper": frozenset({"bow", "lean", "twist"}).union(*ARMS.values())}
# Frames to ease from the shot into the take, and the shortest run that leaves room to do it.
EASE = 8
SHORTEST = 12


def _opposite(k: str) -> str:
    return k[:-1] + ("R" if k[-1] == "L" else "L") if k.endswith(("L", "R")) else k


class Movement(Strict):
    id: Id
    name: Name
    rig: str = Field(pattern=r"^[a-z][a-z0-9-]{0,47}/[1-9][0-9]{0,5}$")
    frames: int = Field(ge=1, le=144)
    height: int = Field(ge=90, le=112)
    tracks: dict[str, list[Keyframe]] = Field(max_length=len(BODY))
    pickups: list[Pickup] = Field(default_factory=list, max_length=24, exclude_if=lambda v: not v)
    contacts: Contacts | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if not (self.tracks or self.pickups or self.contacts) or any(set(row) - BODY for row in [self.tracks, *(p.tracks for p in self.pickups)]):
            raise ValueError("Body tracks required")
        grasp = self.contacts.grasp if self.contacts else None
        Performance.model_validate(
            {
                "version": "performance/1",
                "rig": self.rig,
                "frames": self.frames,
                "contacts": self.contacts,
                "look": {"height": self.height, "palette": "jade", "face": 100, "hair": 100, "shoulders": 100, "scarf": False, "armor": False},
                "set": "cyclorama",
                "prop": "right" if grasp and grasp.side == "R" else "left",
                "pins": [],
                "bind": {},
                "tracks": self.tracks,
                "pickups": self.pickups,
            }
        )
        return self

    def size(self) -> int:
        return validate_tracks(self.tracks, 0, self.frames) + sum(sum(len(keys) for keys in p.tracks.values()) for p in self.pickups)


class Preview(Strict):
    source: Performance
    preset: Score | None = None
    movement: Movement | None = None
    region: Literal["body", "upper", "lower"] = "body"
    mirror: bool = False
    alignment: Alignment = "source"

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.alignment != "source" and (self.preset or self.region == "upper"):
            raise ValueError("Root placement requires body or lower body")
        if (self.preset is None) == (self.movement is None) or self.source.frames > 144 or (self.preset and (self.mirror or self.region != "body")):
            raise ValueError("One movement required")
        return self


def _align(body: Preview, target: Json, written: set[str], has_floor: bool) -> None:
    """Translate the *new* path as a whole. Feet use mm, the root uses cm. Props stay in scene space."""
    if body.alignment == "source":
        return
    if body.region == "upper" or not written.intersection({"shift", "depth"}):
        raise ValueError("No editable root trajectory")
    frame = 0 if body.alignment == "start" else body.source.frames - 1
    aim = pose_at(body.source.model_dump(), frame, REST)
    pose = pose_at(target, frame, REST)
    for key, axis in (("shift", "x"), ("depth", "z")):
        if key not in written:
            continue
        delta = aim[key] - pose[key]
        if not delta:
            continue
        for layer in [target, *target.get("pickups", [])]:
            for k in layer["tracks"].get(key, []):
                k["value"] += delta
        if has_floor:
            for side in ("L", "R"):
                for plant in target["contacts"]["floor"][side]:
                    plant[axis] += 10 * delta
    # Performance.model_validate checks the entire translated path and all foot coordinates.
    # Clamping individual keys would shorten strides while leaving foot plants in place.


def _fit(body: Preview, item: Movement) -> Json:
    """Retime in ticks. Express handedness once in character space and keep world props fixed."""
    src = body.source
    last = src.frames - 1
    scale = src.look.height / item.height
    flip = -1 if body.mirror else 1

    def frame(f: int) -> int:
        if f == item.frames:
            return src.frames
        return nearest(f * last / max(1, item.frames - 1))

    def name(k: str) -> str:
        return _opposite(k) if body.mirror else k

    def eligible(k: str) -> bool:
        return body.region == "body" or (k in LEGS) == (body.region == "lower")

    def rows(tracks: dict[str, list[Keyframe]]) -> Json:
        result: Json = {}
        for k, keys in tracks.items():
            if not eligible(k):
                continue
            dest = name(k)
            if dest in src.pins:
                continue
            coeff = scale if k in ("shift", "rise", "depth") else 1
            if k in SIDED:
                coeff *= flip
            lo, hi = CONTROLS[dest][:2]
            samples = {}
            for key in keys:
                value = nearest(key.value * coeff)
                if not lo <= value <= hi:
                    raise ValueError("Requested scale exceeds body range")
                f = frame(key.frame)
                samples[f] = {"frame": f, "ease": key.ease, "value": value}
            result[dest] = list(samples.values())
        return result

    target = src.model_dump()
    incoming = rows(item.tracks)
    overlay: list[Json] = [{"start": frame(p.start), "end": frame(p.end), "tracks": data} for p in item.pickups if (data := rows(p.tracks))]
    written = set(incoming).union(*(p["tracks"] for p in overlay))
    floor_in = item.contacts.floor if item.contacts and body.region != "upper" else None
    hand_in = item.contacts.grasp if item.contacts and body.region != "lower" else None
    if not (written or floor_in or hand_in):
        raise ValueError("No editable tracks or matching contacts")
    # A pickup-only source must not inherit an unrelated curve in the destination.
    target["tracks"] = {k: v for k, v in target["tracks"].items() if k not in written} | incoming
    windows: dict[tuple[int, int], Json] = {}
    for p in target.pop("pickups", []):
        kept = {k: v for k, v in p["tracks"].items() if k not in written}
        if kept:
            windows[p["start"], p["end"]] = {**p, "tracks": kept}
    for p in overlay:
        start, end = p["start"], p["end"]
        if start == end or (end - start) < len(max(p["tracks"].values(), key=len)):
            raise ValueError("Compressed pickup")
        q = windows.setdefault((start, end), {"start": start, "end": end, "tracks": {}})
        if q["tracks"].keys() & p["tracks"].keys():
            raise ValueError("Overlapping pickup")
        q["tracks"].update(p["tracks"])
    if windows:
        target["pickups"] = list(windows.values())
    c = target.pop("contacts", {})
    original = deepcopy(c)
    clock = item.contacts.clock if item.contacts else None

    def tick(f: int) -> int:
        return f if clock else frame(f)

    if c.get("clock") or clock:
        if body.region != "body" or (src.pins and set(src.pins) & BODY):
            raise ValueError("Cannot mix cropped contact clocks")
        # Never silently drop an unrelated contact when a partial movement uses a different source clock.
        if c.get("floor") and not (floor_in or written & LEGS):
            raise ValueError("A stance still uses the previous clock")
        c = {}
        if (prior := original.get("grasp")) and not hand_in:
            # A static world prop or permanent carry has no phase to retime. A
            # timed handoff must never be implicitly erased by a body-only clip.
            if prior["start"] != prior["end"]:
                raise ValueError("A grip still uses the previous clock")
            at = (clock.span if clock else src.frames) if prior["end"] else 0
            c["grasp"] = {**prior, "start": at, "touch": at, "lift": at, "end": at}
    if body.region != "upper" and (floor_in or written & LEGS):
        c.pop("floor", None)
        if floor_in:
            fl = floor_in
            floor_row: Json = {"clearance": max(15, min(180, nearest(fl.clearance * scale)))}
            for s, track in (("L", fl.L), ("R", fl.R)):
                floor_row[name(s)] = [{"start": tick(p.start), "end": tick(p.end), "x": nearest(p.x * scale * flip), "z": nearest(p.z * scale), "yaw": p.yaw * flip} for p in track]
            c["floor"] = floor_row
        if (c.get("floor") != original.get("floor") or body.alignment != "source") and LEGS.intersection(src.pins):
            raise ValueError("Locked feet")
    if body.region != "lower":
        old = c.get("grasp")
        # A BVH or body-only take can change the wrist, but cannot re-parent
        # a world prop or delete a handoff. Only an explicit grip replaces it.
        if hand_in:
            g = hand_in
            c["grasp"] = {**g.model_dump(), "side": name(g.side), "x": flip * g.x, **{k: tick(getattr(g, k)) for k in ("start", "touch", "lift", "end")}}
        if c.get("grasp") != old:
            for grip in (old, c.get("grasp")):
                if grip and reach(grip["side"]).intersection(src.pins):
                    raise ValueError("Locked grip")
            if "grasp" in c:
                target["prop"] = "left" if c["grasp"]["side"] == "L" else "right"
    if clock and c:
        # Keep the original clock for both effectors. Re-time only the mapping.
        c["clock"] = {"span": clock.span, "ticks": [clock.ticks[nearest(f * (item.frames - 1) / max(1, last))] for f in range(src.frames)]}
    if c.get("floor") or c.get("grasp"):
        target["contacts"] = {**c, "version": "contacts/1"}
    _align(body, target, written, floor_in is not None)
    return target


def preview(body: Preview) -> Json:
    from agent.sandbox.production.edits import compose

    try:
        if body.movement:
            result = _fit(body, body.movement)
        elif body.preset:
            take = body.source.model_dump()
            limits = {k: list(CONTROLS[k][:2]) for k in BODY - set(body.source.pins)}
            change = gesture(take, body.preset, limits)
            result = compose(take, change["tracks"], None, change.get("contacts"))
        else:
            raise ValueError("Missing input")
        return Performance.model_validate(result).model_dump()
    except OffPace:
        raise StudioError("stop_out_of_reach") from None
    except ValueError:
        raise StudioError("motion_infeasible") from None


class Mapping(Strict):
    source: Performance
    joints: Joints
    region: Literal["body", "upper", "lower", "arm_l", "arm_r"] = "body"
    mirror: bool = False
    alignment: Alignment = "source"
    plant: bool = True
    window: Window | None = None
    keep: list[Window] = Field(default_factory=list, max_length=8)

    def local(self) -> bool:
        return self.region.startswith("arm_") or self.window is not None or bool(self.keep)

    def span(self) -> tuple[int, int]:
        return (self.window.start, self.window.end) if self.window else (0, self.source.frames)

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.local():
            start, end = self.span()
            if self.region not in PARTS or self.alignment != "source":
                raise ValueError("Feet and the root belong to the whole shot")
            if end > self.source.frames or any(k.start < start or k.end > end for k in self.keep):
                raise ValueError("Out of range")
        return self


def _runs(held: list[str], start: int, end: int, why: str = "") -> list[tuple[int, int]]:
    edges = [f for f in range(start, end + 1) if (start <= f < end and held[f] == why) != (start < f and held[f - 1] == why)]
    return list(zip(edges[::2], edges[1::2], strict=True))


def _free(body: Mapping, take: Json, lanes: set[str]) -> tuple[list[tuple[int, int]], list[Json]]:
    """The frames this take may write, and the ones it leaves alone with the reason why.

    A run is written as its own pickup, so a frame outside every run keeps its curve instead of an approximation of it.
    """
    start, end = body.span()
    held = [""] * take["frames"]

    def hold(a: int, b: int, why: str) -> None:
        for f in range(max(a, start), min(b, end)):
            held[f] = held[f] or why

    for k in body.keep:
        hold(k.start, k.end, "asked")
    contacts = take.get("contacts") or {}
    grip = contacts.get("grasp")
    # The solver owns the hand for the length of a handoff. A prop already carried simply follows the arm.
    if grip and "bend" + grip["side"] in PARTS[body.region]:
        ticks = contacts["clock"]["ticks"] if contacts.get("clock") else range(take["frames"])
        for f, tick in enumerate(ticks):
            if grip["start"] <= tick < grip["end"]:
                hold(f, f + 1, "grip")
    edits = [(p["start"], p["end"]) for p in take.get("pickups", []) if lanes & p["tracks"].keys()]
    while True:
        runs = _runs(held, start, end)
        # Two local edits cannot share a lane, and a curve cannot be cut exactly between its keys.
        stuck = [(a, b, "edit") for a, b in edits for x, y in runs if a < y and x < b and not (x <= a and b <= y)]
        stuck = stuck or [(a, b, "short") for a, b in runs if b - a < SHORTEST]
        if not stuck:
            kept = sorted((a, b, why) for why in ("asked", "grip", "edit", "short") for a, b in _runs(held, start, end, why))
            return runs, [{"start": a, "end": b, "why": why} for a, b, why in kept]
        for a, b, why in stuck:
            hold(a, b, why)


def _take_over(body: Mapping) -> Json:
    from agent.sandbox.production.edits import compose

    take = body.source.model_dump()
    lanes = set(PARTS[body.region].difference(body.source.pins))
    if not lanes:
        raise ValueError("Every lane is locked")
    runs, kept = _free(body, take, lanes)
    if not runs:
        raise StudioError("takeover_empty")
    first, last = body.span()
    data, scale = transfer(body.joints.fit(last - first), body.source.look.height)
    if body.mirror:
        data = [{_opposite(k): -v if k in SIDED else v for k, v in row.items()} for row in data]
    whole = runs == [(0, take["frames"])]
    pickups = []
    for p in take.pop("pickups", []):
        # An earlier edit of the same lanes is replaced only where the new take covers all of it.
        covered = any(a <= p["start"] and p["end"] <= b for a, b in runs)
        if tracks := {k: v for k, v in p["tracks"].items() if not (covered and k in lanes)}:
            pickups.append({**p, "tracks": tracks})
    result = {**take, "pickups": pickups} if pickups else take
    used = sum(len(v) for layer in [result, *pickups] for k, v in layer["tracks"].items() if not (whole and k in lanes))
    room = min(342, MAX_KEYS - used)
    before = body.source.model_dump()
    limited: set[str] = set()
    for a, b in runs:
        ease = min(EASE, (b - a) // 3)
        rows = []
        for f in range(a, b):
            gap = min(f - a if a else ease, b - 1 - f if b < take["frames"] else ease)
            t = min(1.0, (gap + 1) / (ease + 1))
            old = evaluate(before, f, REST)
            rows.append({k: old[k] + (data[f - first][k] - old[k]) * t**2 * (3 - 2 * t) for k in lanes})
        tracks, clipped = compress(rows, {k: list(CONTROLS[k][:2]) for k in lanes}, room * (b - a) // sum(y - x for x, y in runs))
        limited.update(clipped)
        changes = {k: [{**key, "frame": key["frame"] + a} for key in row] for k, row in tracks.items()}
        result = compose(result, changes, None if whole else {"start": a, "end": b})
    draft = Performance.model_validate(result).model_dump()
    return {"draft": draft, "source_frames": len(body.joints.samples), "scale": round(scale, 5), "limited": sorted(limited), "ground": "omitted", "kept": kept}


def retarget(body: Mapping) -> Json:
    """BVH and local inference use the same semantic frame convention and control decomposition."""
    try:
        region = body.region
        if body.local() or region == "arm_l" or region == "arm_r":
            return _take_over(body)
        take = body.source
        poses = body.joints.fit(take.frames)
        data, scale = transfer(poses, take.look.height)
        tracks, limited = compress(data, {k: list(CONTROLS[k][:2]) for k in BODY}, 342)
        use_floor = body.plant and region != "upper"
        floor = detect(poses, scale) if use_floor else None
        item = Movement.model_validate(
            {
                "id": "0" * 32,
                "name": "BVH",
                "rig": "semantic/1",
                "frames": take.frames,
                "height": take.look.height,
                "tracks": tracks,
                **({"contacts": {"version": "contacts/1", "floor": floor}} if floor else {}),
            }
        )
        target = preview(Preview(source=take, movement=item, region=region, mirror=body.mirror, alignment=body.alignment))
        return {"draft": target, "source_frames": len(body.joints.samples), "scale": round(scale, 5), "limited": limited, "ground": "detected" if floor else "unresolved" if use_floor else "omitted"}
    except StudioError as error:
        raise StudioError("takeover_empty" if error.code == "takeover_empty" else "motion_infeasible") from None
    except ValueError:
        raise StudioError("motion_infeasible") from None
