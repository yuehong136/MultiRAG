"""Project motion shelf and read-only retargeting. Stored movements contain no URLs or renderer authority."""

from copy import deepcopy
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from agent.sandbox.production.anchors import LEGS, Contacts, reach
from agent.sandbox.production.engine.curves import pose_at
from agent.sandbox.production.footsteps import detect
from agent.sandbox.production.phrases import OffPace, Score, gesture, nearest
from agent.sandbox.production.retarget import Joints, compress, transfer
from api.media.studio_blocking import BODY, CONTROLS, REST, Keyframe, Performance, Pickup, validate_tracks
from api.media.studio_script import Id, Name, Strict, StudioError

Json = dict[str, Any]
type Alignment = Literal["source", "start", "end"]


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
        if not body.mirror or not k.endswith(("L", "R")):
            return k
        return k[:-1] + ("R" if k[-1] == "L" else "L")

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
            if k in ("turn", "shift", "lean", "twist", "look", "tilt", "pony", "silk", "orbX", "orb"):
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
    region: Literal["body", "upper", "lower"] = "body"
    mirror: bool = False
    alignment: Alignment = "source"
    plant: bool = True


def retarget(body: Mapping) -> Json:
    """BVH and local inference use the same semantic frame convention and control decomposition."""
    try:
        take = body.source
        poses = body.joints.fit(take.frames)
        data, scale = transfer(poses, take.look.height)
        tracks, limited = compress(data, {k: list(CONTROLS[k][:2]) for k in BODY}, 342)
        use_floor = body.plant and body.region != "upper"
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
        target = preview(Preview(source=take, movement=item, region=body.region, mirror=body.mirror, alignment=body.alignment))
        return {"draft": target, "source_frames": len(body.joints.samples), "scale": round(scale, 5), "limited": limited, "ground": "detected" if floor else "unresolved" if use_floor else "omitted"}
    except (ValueError, StudioError):
        raise StudioError("motion_infeasible") from None
