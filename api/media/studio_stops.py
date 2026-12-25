"""How a model says where a walk stops and what follows. It names the moment and the host does the counting."""

from collections.abc import Collection
from typing import Any, Literal, get_args

from pydantic import Field

from agent.sandbox.production.locomotion import direct
from agent.sandbox.production.phrases import PACE, SWING, WALK, Action, Score, arrival, latest, nearest, strides
from api.media.studio_blocking import Rehearsal
from api.media.studio_script import Strict

Json = dict[str, Any]
# Where an accent is counted from: the first frame, or the one from which the actor stands.
After = Literal["start", "stop"]
# When the head turns to the prop. The answer names it, because a model that had to give signs mixed them up.
Gaze = Literal["all_the_way", "on_arrival", "after_stop"]
# What turns towards the prop.
HEAD = ("look", "nod")
AFTER: tuple[str, ...] = get_args(After)
GAZES: dict[str, str | None] = {"all_the_way": "early", "on_arrival": None, "after_stop": "late"}


class Stop(Strict):
    """The walk of an answer, as far as its end."""

    action: Action
    stop_frame: int = Field(ge=0, le=143)

    def arrive(self, frames: int) -> int | None:
        """The stop to keep with the score. The usual one is left out, so such a walk stays exactly what it always was."""
        return None if self.action not in WALK or self.stop_frame == arrival(frames, self.action) else self.stop_frame


class Placed(Strict):
    control: str
    after: After
    frame: int = Field(ge=0, le=143)
    value: int


class Directed(Stop):
    """The score of one take as a model answers it."""

    travel_cm: int
    beat: int
    strength: int
    lead: str
    facing: int
    gaze: Gaze
    accents: list[Placed]

    def score(self, frames: int) -> Score:
        arrive, gaze = self.arrive(frames), looking(self.action, self.gaze)
        home = standing(frames, self.action, arrive)

        def at(accent: Placed) -> int:
            frame = accent.frame + (home if accent.after == "stop" else 0)
            # A real model repeated the turn four frames after the stop, and the head snapped round. Such a pose waits for the end of the turn.
            turned = home + SWING
            return turned if gaze == "late" and accent.control in HEAD and home < frame < turned else frame

        accents = [{"control": a.control, "frame": at(a), "value": a.value} for a in self.accents]
        return Score.model_validate({**self.model_dump(exclude={"stop_frame"}), "arrive": arrive, "gaze": gaze, "accents": accents})


def standing(frames: int, action: str, arrive: int | None) -> int:
    """The frame from which the actor stands. Without a walk that is the first one."""
    return arrival(frames, action, arrive) if action in WALK else 0


def looking(action: str, gaze: str) -> str | None:
    """Only an approach waits for the prop with its eyes. A pickup follows the hand."""
    return GAZES[gaze] if action == "approach" else None


def roomy(frames: int, home: int) -> bool:
    """Whether the head can still turn after the actor stands."""
    return home + SWING < frames


def stops(motion: Rehearsal, actions: Collection[str]) -> Json:
    """The frames at which each walk may stop. The way there decides the earliest, listed as [up to this many cm, frame]."""
    take = motion.source.model_dump()
    frames = take["frames"]

    def soonest(action: str, cm: int) -> int:
        if motion.intent == "locomotion":
            return direct.soonest(take, Score.model_validate({"action": action, "travel_cm": cm, "beat": 50, "strength": 100, "lead": "L", "facing": 0, "accents": []}))
        return strides(nearest(cm * take["look"]["height"] / 100)) * PACE

    found = {}
    for action in actions:
        if action not in WALK:
            continue
        last = latest(frames, action)
        if motion.cue and motion.cue.touch is not None:
            last = min(last, motion.cue.touch - 2)
        farthest = {soonest(action, cm): cm for cm in range(24, 119)}
        found[action] = {"usual": arrival(frames, action), "earliest": [[cm, frame] for frame, cm in sorted(farthest.items()) if frame <= last], "latest": last}
    return found
