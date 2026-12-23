"""Portable contact intent. Metres are used only at the scene boundary.

Intervals are half-open. A gap between foot plants is a swing. A prop remains in
stage space until the hand closes, then follows its grip point. No scene paths.
"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Tick = Annotated[int, Field(ge=0, le=144)]
Coord = Annotated[int, Field(ge=-2500, le=2500)]
Side = Literal["L", "R"]
LEGS = frozenset({"shift", "rise", "depth", "turn"} | {k + s for s in "LR" for k in ("stride", "stance", "knee", "heel")})
PROP = frozenset({"orbX", "orbZ", "float"})
ARM = ("clavicle", "lift", "open", "swivel", "bend", "roll", "wrist", "grip")


def reach(side: str) -> set[str]:
    return {k + side for k in ARM} | set(PROP)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, allow_inf_nan=False)


class Plant(Strict):
    start: Tick
    end: Tick
    x: Coord
    z: Coord
    yaw: int = Field(ge=-150, le=150)

    @model_validator(mode="after")
    def duration(self) -> Self:
        if self.start >= self.end:
            raise ValueError("Empty foot plant")
        return self


class Floor(Strict):
    L: list[Plant] = Field(min_length=1, max_length=10)
    R: list[Plant] = Field(min_length=1, max_length=10)
    clearance: int = Field(ge=15, le=180)

    @model_validator(mode="after")
    def steps(self) -> Self:
        for row in (self.L, self.R):
            if row[0].start or row[-1].end != self.L[-1].end:
                raise ValueError("The feet must share the shot clock")
            for a, b in zip(row, row[1:], strict=False):
                if b.start - a.end < 2 or (b.x - a.x) ** 2 + (b.z - a.z) ** 2 > 1200**2 or abs(b.yaw - a.yaw) > 120:
                    raise ValueError("Unreachable step")
        # A grounded walking phrase always has at least one supporting leg.
        for frame in range(self.L[-1].end):
            if not any(p.start <= frame < p.end for row in (self.L, self.R) for p in row):
                raise ValueError("Missing support")
        return self


class Grasp(Strict):
    side: Side
    x: Coord
    y: int = Field(ge=600, le=1900)
    z: Coord
    start: Tick
    touch: Tick
    lift: Tick
    end: Tick

    @model_validator(mode="after")
    def order(self) -> Self:
        if not (self.start == self.touch == self.lift == self.end or self.start < self.touch < self.lift < self.end):
            raise ValueError("Unordered handoff")
        return self


class Clock(Strict):
    span: Tick
    ticks: list[Tick] = Field(min_length=1, max_length=144)


class Contacts(Strict):
    clock: Clock | None = Field(default=None, exclude_if=lambda v: v is None)
    version: Literal["contacts/1"]
    floor: Floor | None = Field(default=None, exclude_if=lambda v: v is None)
    grasp: Grasp | None = Field(default=None, exclude_if=lambda v: v is None)

    def validate_for(self, frames: int, prop: str) -> None:
        if not (self.floor or self.grasp) or not 1 <= frames <= 144:
            raise ValueError("Empty or oversized contact track")
        if self.clock:
            if len(self.clock.ticks) != frames or sorted(self.clock.ticks) != self.clock.ticks or self.clock.ticks[-1] >= self.clock.span:
                raise ValueError("Invalid contact clock")
            frames = self.clock.span
        if self.floor and self.floor.L[-1].end != frames:
            raise ValueError("Mismatched floor clock")
        g = self.grasp
        if g and (prop != ("left" if g.side == "L" else "right") or g.end > frames or (g.start == g.end and g.end not in (0, frames)) or (g.start != g.end and g.end >= frames)):
            raise ValueError("Mismatched grip")
