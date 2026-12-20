"""Private drafts and derivation commands. Published versions still use the closed v1 grammar."""

from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from api.media.artwork_protocol import ImageId, Layers, RequestId, StrictModel, _printable
from api.media.template_protocol import Slot, TemplateBinding

BoardId = Slot
SIZES: dict[BoardId, tuple[int, int]] = {"square": (1080, 1080), "wide": (1920, 1080), "story": (1080, 1920)}
Fraction = Annotated[float, Field(ge=0, le=1)]
Revision = Annotated[int, Field(gt=0, le=2147483647)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Position(StrictModel):
    layer_id: ImageId
    x: Fraction
    y: Fraction
    scale: float = Field(ge=0.1, le=4)


class Board(StrictModel):
    id: BoardId
    selected: bool = True
    fit: Literal["cover", "contain", "solid", "follow"] = "cover"
    color: str = Field(default="#ffffff", pattern=r"^#[0-9a-fA-F]{6}$")
    focus_x: Fraction = 0.5
    focus_y: Fraction = 0.5
    title: str | None = Field(default=None, max_length=4096)
    positions: list[Position] = Field(default_factory=list, max_length=99)

    @field_validator("title")
    @classmethod
    def valid_title(cls, value: str | None) -> str | None:
        return _printable(value) if value is not None else None


class DraftState(StrictModel):
    output: Layers | None
    locked: list[ImageId] = Field(default_factory=list, max_length=100)
    headline_id: ImageId | None = None
    template: TemplateBinding | None = None
    boards: list[Board] = Field(min_length=3, max_length=3)

    @model_validator(mode="after")
    def validate_layout(self) -> Self:
        if {board.id for board in self.boards} != set(SIZES):
            raise ValueError("Invalid boards")
        layers = {layer.layer_id: layer for layer in self.output.layers} if self.output else {}
        if len(self.locked) != len(set(self.locked)) or not set(self.locked) <= layers.keys():
            raise ValueError("Invalid lock")
        if self.headline_id and (self.headline_id not in layers or not layers[self.headline_id].text):
            raise ValueError("Invalid headline")
        positions = {key for key, layer in layers.items() if layer.z_index}
        if self.template:
            positions.update(field.layer_id for field in self.template.extras())
        for board in self.boards:
            keys = {p.layer_id for p in board.positions}
            if len(keys) != len(board.positions) or not keys <= positions:
                raise ValueError("Invalid position")
            if (board.title is not None and not self.headline_id) or (not layers and board.fit in ("solid", "follow")):
                raise ValueError("Invalid board option")
        return self


class NewDraft(StrictModel):
    request_id: RequestId
    base_version_id: ImageId
    state: DraftState
    fork: bool = False


class SaveDraft(StrictModel):
    state: DraftState


class Review(StrictModel):
    revision: Revision
    candidate_id: ImageId | None = None


class Derive(StrictModel):
    revision: Revision
    draft_id: ImageId
    request_id: RequestId
    plan_digest: Digest


class ExportPack(StrictModel):
    version_ids: list[ImageId] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(self.version_ids)) != len(self.version_ids):
            raise ValueError("Duplicate versions")
        return self


class Background(StrictModel):
    revision: Revision
    model_id: ImageId
    prompt: str = Field(min_length=1, max_length=4000)

    _valid_prompt = field_validator("prompt")(_printable)


class Approve(Background):
    plan_id: ImageId
    plan_digest: Digest
    request_id: RequestId
    max_calls: int = Field(ge=1, le=1)
    confirm_unpriced: bool


class Decide(StrictModel):
    candidate_id: ImageId
    decision: Literal["review", "accept", "discard"]
