"""Editorial hierarchy. A cue and each continuity choice belong to one placement."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Id = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00-\x1f]+$")]
FPS = 24
RATE = 48000
TICK = RATE // FPS
MAX_FRAMES = 60 * 30 * FPS
Sample = Annotated[int, Field(ge=0, le=MAX_FRAMES * TICK)]


class StudioError(Exception):
    def __init__(self, code: str, status: int = 422) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, allow_inf_nan=False)


class Look(Strict):
    id: Id
    name: Name
    note: str = Field(default="", max_length=600, pattern=r"^[^\x00\r]*$")
    asset_id: Id | None = None


class Role(Strict):
    id: Id
    kind: Literal["character", "prop", "place"]
    versions: list[Look] = Field(min_length=1, max_length=48)


class Pin(Strict):
    role_id: Id
    version_id: Id
    exception: str = Field(default="", max_length=160, pattern=r"^[^\x00-\x1f]*$")


class Voice(Strict):
    asset_id: Id
    in_sample: Sample = 0
    samples: Sample
    volume: int = Field(default=100, ge=0, le=200)


class Line(Strict):
    id: Id
    speaker: str = Field(default="", max_length=48, pattern=r"^[^\x00-\x1f]*$")
    text: str = Field(min_length=1, max_length=280, pattern=r"^[^\x00-\x1f]+$")
    start: Sample
    end: Sample
    subtitle: bool = True
    voice: Voice | None = None

    @model_validator(mode="after")
    def check_duration(self) -> Self:
        if not self.text.strip() or self.end - self.start < RATE // 1000 or "-->" in self.text:
            raise ValueError("invalid dialogue")
        if self.voice and not 0 < self.voice.samples <= self.end - self.start:
            raise ValueError("invalid voice length")
        return self


class Script(Strict):
    scene_id: Id | None = None
    pins: list[Pin] = Field(default_factory=list, max_length=24)
    lines: list[Line] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def check_lines(self) -> Self:
        if len({p.role_id for p in self.pins}) != len(self.pins):
            raise ValueError("duplicate role")
        if any(a.end > b.start for a, b in zip(self.lines, self.lines[1:])):
            raise ValueError("overlapping dialogue")
        return self


class Scene(Strict):
    id: Id
    title: Name
    note: str = Field(default="", max_length=600, pattern=r"^[^\x00\r]*$")


class Episode(Strict):
    id: Id
    title: Name
    scenes: list[Scene] = Field(min_length=1, max_length=512)


class CameraPoint(Strict):
    at: int = Field(ge=0, le=10000)
    x: int = Field(ge=0, le=1000)
    y: int = Field(ge=0, le=1000)
    zoom: int = Field(ge=100, le=250)


class Camera(Strict):
    id: Id
    title: Name
    keys: list[CameraPoint] = Field(min_length=2, max_length=8)

    @model_validator(mode="after")
    def bounds(self) -> Self:
        times = [p.at for p in self.keys]
        if times[0] != 0 or times[-1] != 10000 or times != sorted(set(times)):
            raise ValueError("invalid camera")
        return self


class Book(Strict):
    episodes: list[Episode] = Field(default_factory=list, max_length=128)
    roles: list[Role] = Field(default_factory=list, max_length=256)
    cameras: list[Camera] = Field(default_factory=list, max_length=64)

    def pictures(self) -> set[str]:
        return {v.asset_id for r in self.roles for v in r.versions if v.asset_id}
