"""Two takes of one shot. They share the camera, the light and one set of footsteps, and differ only in the acting."""

from collections.abc import Callable
from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from agent.sandbox.production.edits import compose
from agent.sandbox.production.locomotion import direct
from agent.sandbox.production.phrases import WALK, Action, Cue, Score, Shade, gesture, nearest, shade
from api.media.studio_blocking import CAMERA, CONTROLS, LIGHT, REST, Performance, Rehearsal
from api.media.studio_script import Id, Strict, StudioError
from api.skills.usage import Hash, Pin

Json = dict[str, Any]
KEYS = ("A", "B")
NEUTRAL = 100
Line = Annotated[str, Field(pattern=r"^[^\x00-\x1f\x7f<>]*$")]


class Move(Strict):
    """What both takes do. The acting of one take can never move a foot of the other."""

    action: Action
    travel_cm: int = Field(ge=24, le=118)
    beat: int = Field(ge=24, le=78)
    lead: Literal["L", "R"]
    facing: int = Field(ge=-28, le=28)
    touch: int | None = Field(default=None, ge=0, le=143, exclude_if=lambda v: v is None)


class Acting(Strict):
    label: Line = Field(min_length=1, max_length=24)
    note: Line = Field(min_length=1, max_length=140)
    strength: int = Field(ge=55, le=120)
    accents: list[Shade] = Field(max_length=10)

    @model_validator(mode="after")
    def readable(self) -> Self:
        if any(not text.strip() or not text.isprintable() or "://" in text for text in (self.label, self.note)):
            raise ValueError("Invalid text")
        return self


class Takes(Strict):
    revision_id: Id
    clip_id: Id
    asset: Hash
    pin: Pin
    source: Performance
    # Authored movement, or two samples of the local walking model.
    intent: Literal["sequence", "locomotion"] = "sequence"
    feet: Literal["source", "new"]
    move: Move
    versions: list[Acting] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if self.pin.provider != "assets" or len({v.label.strip() for v in self.versions}) != len(self.versions):
            raise ValueError("Two named takes of one approved Skill")
        return self


class Choice(Strict):
    job_id: Id
    approval: Hash
    previous: Id | None


def scored(move: Move, strength: int = NEUTRAL) -> Score:
    return Score.model_validate({**move.model_dump(exclude={"touch"}), "strength": strength, "accents": []})


def follow(move: Move, floor: Json, height: int, fits: Callable[[Move], bool] = lambda _: True) -> Move:
    """Read the walk back from the footsteps of the shot, so the acting cannot restate it."""
    if move.action not in WALK:
        return move
    start = {floor[side][0]["z"] for side in "LR"}
    yaw = {floor[side][-1]["yaw"] for side in "LR"}
    if len(start) != 1 or len(yaw) != 1 or any(len(floor[side]) < 2 for side in "LR"):
        raise StudioError("feet_mismatch")
    distance = (34 - start.pop()) / 10
    lead = "L" if floor["L"][0]["end"] < floor["R"][0]["end"] else "R"
    turn = {"facing": yaw.pop()} if move.action == "walk" else {}
    for cm in range(24, 119):
        found = Move.model_validate({**move.model_dump(), "travel_cm": cm, "lead": lead, **turn}) if nearest(cm * height / 100) == distance else None
        if found and fits(found):
            return found
    raise StudioError("feet_mismatch")


def steady(source: Json, result: Json, floor: Json | None) -> bool:
    """The camera, the light and every pinned lane keep their keys, and the feet land where they were promised."""
    fixed = CAMERA | LIGHT | set(source["pins"])

    def lanes(take: Json) -> list[Json]:
        kept = [{**p, "tracks": {k: v for k, v in p["tracks"].items() if k in fixed}} for p in take.get("pickups", [])]
        return [{k: v for k, v in take["tracks"].items() if k in fixed}, *(p for p in kept if p["tracks"])]

    same = all(source[k] == result[k] for k in ("frames", "look", "set", "prop", "bind", "pins"))
    return same and lanes(source) == lanes(result) and (result.get("contacts") or {}).get("floor") == floor


def settle(body: Takes) -> tuple[Rehearsal, Json | None, list[Score]]:
    """Fix the footsteps before anything is generated. Neither take is measured to place the other.
    A sampled body only shares footsteps in the rhythm of the walking model. Others would leave it leaning over a lifted foot."""
    source = body.source.model_dump()
    held = source.get("contacts") or {}
    try:
        cue = {"action": body.move.action, "touch": body.move.touch} if body.move.touch is not None else None
        motion = Rehearsal.model_validate({"scope": "action", "intent": body.intent, "source": source, **({"cue": cue} if cue else {})})
        pin: Cue | None = motion.cue
        limits = {k: list(CONTROLS[k][:2]) for k in motion.writable()}
        move = body.move
        sampled = body.intent == "locomotion"
        if sampled and move.action not in direct.allowed(source, set(limits)):
            raise StudioError("invalid_plan")
        floor = None
        if body.feet == "source":
            floor = held.get("floor")
            if floor is None:
                raise StudioError("feet_missing")
            fits = (lambda m: direct.keeps(source, scored(m), floor)) if sampled else (lambda _: True)
            move = follow(move, floor, source["look"]["height"], fits)
        if sampled:
            floor = floor or direct.agree(source, scored(move))
        else:
            steps = (gesture(source, scored(move), limits, pin).get("contacts") or {}).get("floor")
            if floor is not None and (steps is None or any(steps[side] != floor[side] for side in "LR")):
                raise StudioError("feet_mismatch")
            floor = floor or steps
        scores = [scored(move, v.strength) for v in body.versions]
        results = []
        for score, acting in zip(scores, body.versions, strict=True):
            # For a sampled walk this rehearses everything but the body, so a wrong beat fails before the wait.
            patch = gesture(source, score, limits, pin, None if sampled else floor)
            if sampled:
                patch["contacts"]["floor"] = floor
            result = compose(source, shade(source, patch["tracks"], acting.accents, limits, REST), None, patch.get("contacts"))
            if Performance.model_validate(result).model_dump() != result or not steady(source, result, floor):
                raise ValueError("The shot moved")
            results.append(result)
    except StudioError:
        raise
    except (ValueError, TypeError, KeyError):
        raise StudioError("invalid_plan") from None
    if results[0] == results[1] and not sampled:
        raise StudioError("takes_identical")
    return motion, floor, scores
