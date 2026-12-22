"""The only executable language for Studio skills. Data in, one typed operation out."""

from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from api.media.studio_protocol import Coord, Frame, Id, Span, Strict

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")]
Guide = Annotated[str, StringConstraints(strip_whitespace=True, max_length=480, pattern=r"^[^\x00-\x09\x0b-\x1f\x7f]*$")]
Builtin = Literal["push", "drift", "reveal", "cover", "choreo", "variations", "relight", "animate"]


class Point(Strict):
    at: int = Field(ge=0, le=10000)
    x: Coord
    y: Coord
    zoom: int = Field(ge=100, le=250)


class Hold(Strict):
    """Protect one stationary interval, counting both boundary frames at Studio's 24 fps."""

    edge: Literal["start", "end"]
    frames: int = Field(ge=2, le=287)


class Camera(Strict):
    tool: Literal["camera/1"]
    points: list[Point] = Field(min_length=2, max_length=8)
    hold: Hold | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def timeline(self) -> Self:
        times = [p.at for p in self.points]
        if times != sorted(set(times)) or times[0] != 0 or times[-1] != 10000:
            raise ValueError("skill_curve")
        if self.hold is None and "hold" in self.model_fields_set:
            raise ValueError("skill_hold")
        if self.hold:
            a, b = self.points[:2] if self.hold.edge == "start" else self.points[-2:]
            if len(times) < 3 or (a.x, a.y, a.zoom) != (b.x, b.y, b.zoom):
                raise ValueError("skill_hold")
        return self


class Titles(Strict):
    tool: Literal["title/1"]
    patterns: list[Annotated[str, StringConstraints(min_length=6, max_length=120, pattern=r"^[^\x00-\x09\x0b-\x1f\x7f]+$")]] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def slots(self) -> Self:
        for pattern in self.patterns:
            if pattern.count("{text}") != 1 or pattern.count("{") != 1 or pattern.count("}") != 1 or pattern.count("\n") > 10:
                raise ValueError("skill_placeholder")
        if len(set(self.patterns)) != len(self.patterns):
            raise ValueError("skill_duplicate")
        return self


GuidedTool = Literal["choreo/1", "ideas/1", "look/1", "animate/1"]


class Guided(Strict):
    tool: GuidedTool
    guide: Guide


Recipe = Annotated[Camera | Titles | Guided, Field(discriminator="tool")]


def route(recipe: Recipe) -> str | None:
    if isinstance(recipe, Guided):
        return {"choreo/1": "ideas", "ideas/1": "ideas", "look/1": "whole", "animate/1": "first"}[recipe.tool]
    return None


class Package(Strict):
    schema_version: Literal["cairvo-skill/1"]
    title: Title
    recipe: Recipe


class Edition(Strict):
    package: Package
    visibility: Literal["private", "team"]
    model_id: Id | None = None

    @model_validator(mode="after")
    def binding(self) -> Self:
        if bool(self.model_id) != bool(route(self.package.recipe)):
            raise ValueError("skill_binding")
        return self


class Controls(Strict):
    strength: int = Field(default=100, ge=0, le=150)
    mirror: bool = False
    reverse: bool = False


class Invocation(Strict):
    source: Builtin | Id
    controls: Controls = Field(default_factory=Controls)
    value: str = Field(default="", max_length=1200, pattern=r"^[^\x00-\x09\x0b-\x1f\x7f]*$", repr=False)


class ToolCheck(Strict):
    """Metadata-only check. The caller cannot send assets, text or a call authorization."""

    revision_id: Id
    target_id: Id
    start: Frame
    end: Span
    tool: GuidedTool
    model_id: Id


class Rehearse(Strict):
    revision_id: Id
    target_id: Id
    start: Frame
    end: Span
    frame: Frame
    language: Literal["zh", "en"]
    model_id: Id | None = None
    skill: Invocation
    crop: Coord = Field(default=500, exclude_if=lambda v: v == 500)


def path(*points: tuple[int, int, int, int]) -> Camera:
    return Camera(tool="camera/1", points=[Point(at=t, x=x, y=y, zoom=z) for t, x, y, z in points])


BUILTINS: dict[str, Recipe] = {
    "push": path((0, 500, 500, 100), (2200, 500, 500, 104), (8000, 500, 500, 128), (10000, 500, 500, 132)),
    "drift": path((0, 130, 460, 132), (4500, 450, 470, 139), (10000, 870, 520, 132)),
    "reveal": path((0, 600, 620, 165), (5800, 545, 530, 117), (10000, 500, 500, 100)),
    "cover": Titles(tool="title/1", patterns=["{text} · 01", "「{text}」", "— {text} —"]),
    "choreo": Guided(tool="choreo/1", guide=""),
    "variations": Guided(tool="ideas/1", guide=""),
    "relight": Guided(tool="look/1", guide=""),
    "animate": Guided(tool="animate/1", guide=""),
}
