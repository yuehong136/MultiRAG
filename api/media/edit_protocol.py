"""Revisioned vector annotations in the display-oriented coordinate space of one full export."""

from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from api.media.artwork_protocol import ImageId, RequestId, StrictModel

MAX_TASKS = 6
GRID = 10_000
Coord = Annotated[int, Field(ge=0, le=GRID)]
Revision = Annotated[int, Field(gt=0, lt=2**31)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def _text(value: str) -> str:
    if any(c != "\n" and not c.isprintable() for c in value):
        raise ValueError("invalid_note")
    return value


class Point(StrictModel):
    x: Coord
    y: Coord


class Mark(StrictModel):
    kind: Literal["pin", "box", "arrow", "brush", "erase"]
    points: list[Point] = Field(min_length=1, max_length=256)
    width: int = Field(ge=30, le=4000, default=500)
    note: str = Field(max_length=600, default="")

    _label = field_validator("note")(_text)

    @model_validator(mode="after")
    def geometry(self) -> Self:
        count = len(self.points)
        if self.kind == "pin" and count != 1:
            raise ValueError("pin")
        if self.kind in {"box", "arrow"}:
            a, b = self.points[0], self.points[-1]
            if count != 2 or a == b or (self.kind == "box" and (a.x >= b.x or a.y >= b.y)):
                raise ValueError("geometry")
        if self.kind == "erase" and self.note:
            raise ValueError("erase")
        return self


class EditTask(StrictModel):
    id: ImageId
    version_id: ImageId
    mode: Literal["guide", "strict"]
    feather_px: int = Field(ge=0, le=64, default=0)
    prompt: str = Field(max_length=2000, default="")
    marks: list[Mark] = Field(default_factory=list, max_length=12)

    _prompt = field_validator("prompt")(_text)

    @model_validator(mode="after")
    def check_mode(self) -> Self:
        if self.mode != "strict" and self.feather_px:
            raise ValueError("feather_mode")
        for mark in self.marks:
            if (self.mode == "strict" and mark.kind not in {"brush", "erase", "box"}) or (self.mode == "guide" and mark.kind == "erase"):
                raise ValueError("mark_mode")
        return self

    def method(self) -> Literal["whole", "mask", "markup"]:
        if self.mode == "strict":
            return "mask"
        return "markup" if self.marks else "whole"


class EditState(StrictModel):
    model_id: ImageId | None = None
    tasks: list[EditTask] = Field(min_length=1, max_length=MAX_TASKS)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({t.id for t in self.tasks}) != len(self.tasks) or sum(len(m.points) for t in self.tasks for m in t.marks) > 4096:
            raise ValueError("tasks")
        return self


class SaveEdits(StrictModel):
    state: EditState


class NewEdits(SaveEdits):
    request_id: RequestId
    base_version_id: ImageId
    fork: bool = False


class Target(StrictModel):
    task_id: ImageId
    previous_id: ImageId | None = None


class PlanEdits(StrictModel):
    revision: Revision
    targets: list[Target] = Field(min_length=1, max_length=MAX_TASKS)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({t.task_id for t in self.targets}) != len(self.targets):
            raise ValueError("targets")
        return self


class ApproveEdits(PlanEdits):
    request_id: RequestId
    plan_id: ImageId
    plan_digest: Digest
    max_calls: int = Field(ge=1, le=MAX_TASKS)
    confirm_unpriced: bool = False
    confirm_overlap: bool = False
    confirm_unknown: bool = False


class DecideEdits(StrictModel):
    request_id: RequestId
    revision: Revision
    item_ids: list[ImageId] = Field(min_length=1, max_length=MAX_TASKS)
    decision: Literal["accept", "discard", "cancel"]
    accept_original: bool = False

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(self.item_ids)) != len(self.item_ids):
            raise ValueError("items")
        return self
