"""Two takes of one shot. They share the camera, the light and one set of footsteps, and differ only in the acting."""

from collections.abc import Collection
from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator
from pydantic_core import from_json

from agent.sandbox.production.edits import compose
from agent.sandbox.production.locomotion import direct
from agent.sandbox.production.phrases import SWING, WALK, Action, Cue, OffPace, Score, Shade, adjustable, arrival, gesture, nearest, shade
from api.media.studio_blocking import CAMERA, CONTROLS, LIGHT, REST, Performance, Rehearsal
from api.media.studio_script import Id, Strict, StudioError
from api.media.studio_stops import After, Gaze, Stop, looking, standing
from api.skills.usage import Hash, Pin

Json = dict[str, Any]
KEYS = ("A", "B")
NEUTRAL = 100
PLAIN: Json = {"travel_cm": 40, "lead": "L"}
# Directions by name, from the actor's own side. A real model that had to give the sign wrote "head down" and raised the head.
WAYS = {
    "head_down": ("nod", 1),
    "head_up": ("nod", -1),
    "head_turn_left": ("look", 1),
    "head_turn_right": ("look", -1),
    "head_tilt_left": ("tilt", -1),
    "head_tilt_right": ("tilt", 1),
    "chest_forward": ("bow", 1),
    "chest_back": ("bow", -1),
    "chest_turn_left": ("twist", 1),
    "chest_turn_right": ("twist", -1),
    "chest_lean_left": ("lean", 1),
    "chest_lean_right": ("lean", -1),
    "left_fingers_close": ("gripL", 1),
    "left_fingers_open": ("gripL", -1),
    "right_fingers_close": ("gripR", 1),
    "right_fingers_open": ("gripR", -1),
    "left_wrist_curl": ("wristL", 1),
    "left_wrist_extend": ("wristL", -1),
    "right_wrist_curl": ("wristR", 1),
    "right_wrist_extend": ("wristR", -1),
    "left_palm_up": ("rollL", 1),
    "left_palm_down": ("rollL", -1),
    "right_palm_up": ("rollR", 1),
    "right_palm_down": ("rollR", -1),
    "hair_swing": ("pony", 1),
    "hair_swing_back": ("pony", -1),
    "sash_swing": ("silk", 1),
    "sash_swing_back": ("silk", -1),
    "prop_spin": ("orb", 1),
    "prop_spin_back": ("orb", -1),
}
Line = Annotated[str, Field(pattern=r"^[^\x00-\x1f\x7f<>]*$")]


class Move(Strict):
    """What both takes do. The acting of one take can never move a foot of the other."""

    action: Action
    travel_cm: int = Field(ge=24, le=118)
    beat: int = Field(ge=24, le=78)
    lead: Literal["L", "R"]
    facing: int = Field(ge=-28, le=28)
    touch: int | None = Field(default=None, ge=0, le=143, exclude_if=lambda v: v is None)
    arrive: int | None = Field(default=None, ge=0, le=143, exclude_if=lambda v: v is None)


class Acting(Strict):
    label: Line = Field(min_length=1, max_length=24)
    note: Line = Field(min_length=1, max_length=140)
    strength: int = Field(ge=55, le=120)
    accents: list[Shade] = Field(max_length=10)
    # The eyes may find the prop at another moment than in the other take, because they move no foot.
    gaze: Literal["early", "late"] | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def readable(self) -> Self:
        if any(not text.strip() or not text.isprintable() or "://" in text for text in (self.label, self.note)):
            raise ValueError("Invalid text")
        return self


class Push(Strict):
    """One accent as a model answers it. It says when the body starts to move, so nothing meant for after the stop shows before it."""

    way: str
    after: After
    begins: int = Field(ge=0, le=143)
    degrees: int = Field(ge=1, le=45)

    def shade(self, home: int) -> Shade:
        control, sign = WAYS[self.way]
        return Shade(control=control, frame=(home if self.after == "stop" else 0) + self.begins + SWING, by=sign * self.degrees)


class Part(Strict):
    """One take as a model answers it."""

    label: str
    note: str
    strength: int
    gaze: Gaze
    accents: list[Push]

    def acting(self, action: str, home: int) -> Acting:
        accents = [a.shade(home).model_dump() for a in self.accents]
        return Acting.model_validate({**self.model_dump(exclude={"accents"}), "accents": accents, "gaze": looking(action, self.gaze)})


class Order(Strict):
    """The shot, the approved Skill and the footsteps, whoever decides the acting."""

    revision_id: Id
    clip_id: Id
    asset: Hash
    pin: Pin
    source: Performance
    # Authored movement, or two samples of the local walking model.
    intent: Literal["sequence", "locomotion"] = "sequence"
    feet: Literal["source", "new"]

    @model_validator(mode="after")
    def approved(self) -> Self:
        if self.pin.provider != "assets":
            raise ValueError("Invalid pin")
        return self


class Takes(Order):
    """Both takes are given. No model is called."""

    move: Move
    versions: list[Acting] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({v.label.strip() for v in self.versions}) != len(self.versions):
            raise ValueError("Two takes need two names")
        return self


class Ask(Order):
    """One direction for both takes. A single paid answer decides the movement they share and the acting of each."""

    # Further approved Skills. The answer names the one both takes follow, as it does for a single take.
    alternatives: list[Pin] = Field(default_factory=list, max_length=3, exclude_if=lambda v: not v)
    model_id: Id
    goal: str = Field(min_length=1, max_length=1800, pattern=r"^[^\x00]*$")
    language: Literal["zh", "en"]
    confirm_one_call: Literal[True]
    # The director may pin the action, and the frame of the touch. The model decides the rest.
    cue: Cue | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if any(p.provider != "assets" for p in self.alternatives) or any(p in self.skills()[:i] for i, p in enumerate(self.skills())):
            raise ValueError("Invalid pin")
        if self.cue and self.cue.arrive is not None:
            raise ValueError("The stop belongs to the answer")
        return self

    def skills(self) -> list[Pin]:
        return [self.pin, *self.alternatives]


class Choice(Strict):
    job_id: Id
    approval: Hash
    previous: Id | None


def scored(move: Move, strength: int = NEUTRAL, gaze: str | None = None) -> Score:
    return Score.model_validate({**move.model_dump(exclude={"touch"}), "strength": strength, "accents": [], "gaze": gaze})


def stopped(floor: Json) -> int:
    """The frame at which the last foot is down."""
    return max(int(floor[side][-1]["start"]) for side in "LR") + 1


def follow(move: Move, floor: Json, take: Json, sampled: bool = False) -> Move:
    """Read the walk back from the footsteps of the shot, its stop included, so the acting cannot restate it."""
    if move.action not in WALK:
        return move
    start = {floor[side][0]["z"] for side in "LR"}
    yaw = {floor[side][-1]["yaw"] for side in "LR"}
    if len(start) != 1 or len(yaw) != 1 or any(len(floor[side]) < 2 for side in "LR"):
        raise StudioError("feet_mismatch")
    distance = (34 - start.pop()) / 10
    lead = "L" if floor["L"][0]["end"] < floor["R"][0]["end"] else "R"
    turn = {"facing": yaw.pop()} if move.action == "walk" else {}
    home = stopped(floor)
    for cm in range(24, 119):
        if nearest(cm * take["look"]["height"] / 100) != distance:
            continue
        found = move.model_copy(update={"travel_cm": cm, "lead": lead, "arrive": None if home == arrival(take["frames"], move.action) else home, **turn})
        if not sampled:
            return found
        if score := direct.read(take, scored(found), floor):
            return found.model_copy(update={"arrive": score.arrive})
    raise StudioError("feet_mismatch")


def steady(source: Json, result: Json, floor: Json | None) -> bool:
    """The camera, the light and every pinned lane keep their keys, and the feet land where they were promised."""
    fixed = CAMERA | LIGHT | set(source["pins"])

    def lanes(take: Json) -> list[Json]:
        kept = [{**p, "tracks": {k: v for k, v in p["tracks"].items() if k in fixed}} for p in take.get("pickups", [])]
        return [{k: v for k, v in take["tracks"].items() if k in fixed}, *(p for p in kept if p["tracks"])]

    same = all(source[k] == result[k] for k in ("frames", "look", "set", "prop", "bind", "pins"))
    return same and lanes(source) == lanes(result) and (result.get("contacts") or {}).get("floor") == floor


def rehearse(body: Order, cue: Cue | None = None) -> Rehearsal:
    """What either take may write, checked against the pins of the shot."""
    try:
        return Rehearsal.model_validate({"scope": "action", "intent": body.intent, "source": body.source.model_dump(), **({"cue": cue.model_dump()} if cue else {})})
    except ValueError:
        raise StudioError("invalid_plan") from None


def _limits(motion: Rehearsal) -> dict[str, list[int]]:
    return {k: list(CONTROLS[k][:2]) for k in motion.writable()}


def _moves(motion: Rehearsal) -> list[str]:
    return (direct.allowed if motion.intent == "locomotion" else adjustable)(motion.source.model_dump(), motion.writable())


def agree(motion: Rehearsal, feet: str, move: Move) -> tuple[Move, Json | None]:
    """Fix the footsteps before anything is generated. Neither take is measured to place the other.
    A sampled body only shares footsteps in the rhythm of the walking model. Others would leave it leaning over a lifted foot."""
    source = motion.source.model_dump()
    sampled = motion.intent == "locomotion"
    if sampled and move.action not in _moves(motion):
        raise StudioError("invalid_plan")
    floor = None
    if feet == "source":
        floor = (source.get("contacts") or {}).get("floor")
        if floor is None:
            raise StudioError("feet_missing")
        move = follow(move, floor, source, sampled)
    if sampled:
        return move, floor or direct.agree(source, scored(move))
    try:
        steps = (gesture(source, scored(move), _limits(motion), motion.cue).get("contacts") or {}).get("floor")
    except OffPace:
        if floor is None:
            raise
        # The shot stops where this action cannot, such as a pickup after a walk to the last frame.
        raise StudioError("feet_mismatch") from None
    if floor is not None and (steps is None or any(steps[side] != floor[side] for side in "LR")):
        raise StudioError("feet_mismatch")
    return move, floor or steps


def act(motion: Rehearsal, move: Move, floor: Json | None, acting: Acting) -> Json:
    """One take on the agreed footsteps. For a sampled walk this rehearses everything but the body, so a wrong beat fails before the wait."""
    source = motion.source.model_dump()
    limits = _limits(motion)
    sampled = motion.intent == "locomotion"
    patch = gesture(source, scored(move, acting.strength, acting.gaze), limits, motion.cue, None if sampled else floor)
    if sampled:
        patch["contacts"]["floor"] = floor
    tracks = shade(source, patch["tracks"], acting.accents, limits, REST)
    if not source.get("pickups") and {**source["tracks"], **tracks} == source["tracks"] and patch.get("contacts", source.get("contacts")) == source.get("contacts"):
        raise StudioError("take_unchanged")
    result = compose(source, tracks, None, patch.get("contacts"))
    if Performance.model_validate(result).model_dump() != result or not steady(source, result, floor):
        raise ValueError("The shot moved")
    return result


def settle(body: Takes) -> tuple[Rehearsal, Json | None, list[Score]]:
    """Check two given takes against the shot, before either is queued."""
    motion = rehearse(body)
    try:
        move, floor = agree(motion, body.feet, body.move)
        if move.touch is not None:
            motion = rehearse(body, Cue(action=move.action, touch=move.touch, arrive=move.arrive))
        results = [act(motion, move, floor, v) for v in body.versions]
    except StudioError:
        raise
    except OffPace:
        raise StudioError("stop_out_of_reach") from None
    except (ValueError, TypeError, KeyError):
        raise StudioError("invalid_plan") from None
    if results[0] == results[1] and body.intent != "locomotion":
        raise StudioError("takes_identical")
    return motion, floor, [scored(move, v.strength, v.gaze) for v in body.versions]


def eligible(motion: Rehearsal, feet: str) -> list[str]:
    """The actions a model may pick from, so a paid answer always fits the footsteps. A shot that keeps its walk keeps walking."""
    found = [motion.cue.action] if motion.cue else _moves(motion)
    if feet == "new":
        return found
    floor = (motion.source.model_dump().get("contacts") or {}).get("floor")
    if floor is None:
        raise StudioError("feet_missing")
    if len(floor["L"]) + len(floor["R"]) > 2 and not motion.cue:
        found = [k for k in found if k in WALK]
    fits = []
    for action in found:
        try:
            agree(motion, feet, Move.model_validate({**PLAIN, "action": action, "beat": 50, "facing": 0}))
        except (StudioError, ValueError):
            continue
        fits.append(action)
    if not fits:
        raise StudioError("feet_mismatch")
    return fits


def arrivals(motion: Rehearsal, actions: list[str]) -> dict[str, int]:
    """The frame from which each action stands on the footsteps the shot keeps."""
    found = {}
    for action in actions:
        move, _ = agree(motion, "source", Move.model_validate({**PLAIN, "action": action, "beat": 50, "facing": 0}))
        found[action] = standing(motion.source.frames, action, move.arrive)
    return found


def divide(raw: str, motion: Rehearsal, feet: str, skills: Collection[str]) -> tuple[str, Json | None, list[tuple[Acting, Score] | str]]:
    """Split the one answer in two. A fault in what they share stops both takes. A fault in one leaves its partner usable, and its code takes that place."""
    try:
        if not raw or len(raw) > 8000:
            raise ValueError("No answer")
        reply = from_json(raw)
        if reply.keys() != {"skill", "move", *KEYS} or reply["skill"] not in skills:
            raise ValueError("Not two takes")
        # The model is never asked for a walk the shot already has.
        walk = {k: v for k, v in reply["move"].items() if k != "stop_frame"}
        move = Move.model_validate({**walk, **(PLAIN if feet == "source" else {})})
        if move.touch is not None or move.arrive is not None or move.action not in eligible(motion, feet):
            raise ValueError("Unauthorized movement")
        if feet == "new":
            stop = Stop.model_validate({k: reply["move"][k] for k in ("action", "stop_frame")})
            move = move.model_copy(update={"arrive": stop.arrive(motion.source.frames)})
        move, floor = agree(motion, feet, move)
        home = standing(motion.source.frames, move.action, move.arrive)
    except (StudioError, ValueError, TypeError, KeyError, AttributeError):
        raise StudioError("invalid_proposal") from None
    parts: list[tuple[Acting, Score] | str] = []
    results = []
    for letter in KEYS:
        try:
            acting = Part.model_validate(reply[letter]).acting(move.action, home)
            results.append(act(motion, move, floor, acting))
            parts.append((acting, scored(move, acting.strength, acting.gaze)))
        except StudioError as err:
            parts.append(err.code)
        except (ValueError, TypeError, KeyError):
            parts.append("invalid_proposal")
    if len(results) == 2 and results[0] == results[1] and motion.intent != "locomotion":
        raise StudioError("takes_identical")
    return reply["skill"], floor, parts
