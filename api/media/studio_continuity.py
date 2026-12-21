"""A placement index, not a transcript. Connect discontinuous appearances without guessing what happened off screen."""

from typing import Any, Literal, Self

from pydantic import Field, model_validator

from api.media.studio_direction import MAX_SECONDS
from api.media.studio_protocol import FPS, Clip, Cut, Id, Shot, Strict, StudioError
from api.media.studio_script import Book, Pin, Script

Json = dict[str, Any]


class Correction(Strict):
    revision_id: Id
    role_id: Id
    version_id: Id
    targets: list[Id] = Field(min_length=1, max_length=2048)
    action: Literal["align", "exception", "attach"]
    reason: str = Field(default="", max_length=160, pattern=r"^[^\x00-\x1f\x7f]*$", repr=False)

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if len(set(self.targets)) != len(self.targets) or (self.action == "exception") != bool(self.reason.strip()):
            raise ValueError("explicit correction required")
        return self


def _block(clip: Clip, shot: Shot) -> str | None:
    if not clip.take_id:
        return "slate"
    if clip.locked:
        return "locked"
    if not 2 <= clip.frames <= MAX_SECONDS * FPS:
        return "duration"
    if len(shot.takes) >= 32:
        return "full"
    return None


def segments(doc: Cut) -> list[Json]:
    """Named scenes take precedence. Until the cut has a script, contiguous shot groups are virtual scenes."""
    shots = {shot.id: shot for shot in doc.shots}
    groups: list[Json] = []
    frame = 0
    last = ""
    for i, c in enumerate(doc.clips):
        scene = c.script.scene_id if c.script else None
        name = shots[c.shot_id].scene.strip()
        # Never combine unnamed shots, or join two different scenes that happen to have the same title.
        key = "scene:" + scene if scene else "group:" + name if name else "clip:" + c.id
        if key != last:
            groups.append({"id": scene or c.id, "scripted": bool(scene), "index": i, "start": frame})
            last = key
        frame += c.frames
        groups[-1].update(stop=i + 1, end=frame)
    return groups


def atlas(doc: Cut) -> Json:
    """One pass over actual uses. A jump is a cue for inspection, not automatically an error."""
    shots = {shot.id: shot for shot in doc.shots}
    groups = segments(doc)
    roles = {r.id: r for r in (doc.book or Book()).roles}
    tracks: dict[str, list[Json]] = {r: [] for r in roles}
    blocks: list[str | None] = []
    for scene, g in enumerate(groups):
        for i in range(g["index"], g["stop"]):
            c = doc.clips[i]
            blocks.append(_block(c, shots[c.shot_id]))
            for pin in c.script.pins if c.script else ():
                thread = tracks[pin.role_id]
                previous = thread[-1] if thread else None
                stale = roles[pin.role_id].versions[-1].id != pin.version_id
                status = "exception" if pin.exception.strip() else "stale" if stale else "current"
                thread.append(
                    {
                        "index": i,
                        "scene": scene,
                        "status": status,
                        "change": bool(previous and previous["version"] != pin.version_id),
                        "gap": scene - previous["scene"] - 1 if previous and previous["scene"] < scene else 0,
                        "version": pin.version_id,
                    }
                )
    return {"groups": groups, "blocks": blocks, "threads": [{"role_id": k, "uses": v} for k, v in tracks.items()]}


def correct(doc: Cut, command: Correction) -> Cut:
    """Preview an explicit set. There is no implicit 'all': even an exception in bulk selection aborts the edit."""
    role = next((r for r in (doc.book or Book()).roles if r.id == command.role_id), None)
    if role is None or command.version_id not in {v.id for v in role.versions}:
        raise StudioError("look_changed", 409)
    latest = role.versions[-1].id
    targets = set(command.targets)
    out = doc.model_copy(deep=True)
    changed = 0
    for c in out.clips:
        if c.id not in targets:
            continue
        if c.locked:
            raise StudioError("placement_locked", 409)
        script = c.script or Script()
        pin = next((p for p in script.pins if p.role_id == role.id), None)
        if command.action == "attach":
            if pin or latest != command.version_id or len(script.pins) >= 24:
                raise StudioError("look_changed", 409)
            script.pins.append(Pin(role_id=role.id, version_id=latest))
        else:
            if not pin or pin.version_id != command.version_id or pin.exception.strip() or pin.version_id == latest:
                raise StudioError("look_changed", 409)
            if command.action == "exception":
                pin.exception = command.reason.strip()
            else:
                pin.version_id = latest
        c.script = script
        changed += 1
    if changed != len(targets):
        raise StudioError("mission_scope", 409)
    return Cut.model_validate(out.model_dump())
