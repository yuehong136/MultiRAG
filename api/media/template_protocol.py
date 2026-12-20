"""Private layout bindings. A template never changes the published artwork grammar."""

from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from api.media.artwork_protocol import Caption, ImageId, RequestId, StrictModel, _printable

Slot = Literal["square", "wide", "story"]
Role = Literal["headline", "date", "text"]
Name = Annotated[str, Field(min_length=1, max_length=80)]


class FieldChoice(StrictModel):
    role: Role
    layer_id: ImageId | None = None
    caption: Caption | None = None
    movable: bool = True

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.layer_id is None) == (self.caption is None):
            raise ValueError("field_source")
        if self.caption and (self.role == "text" or not 16 <= self.caption.size_px <= 144 or not self.caption.size_px <= self.caption.line_height_px <= 192):
            raise ValueError("field_size")
        return self


class NewTemplate(StrictModel):
    request_id: RequestId
    draft_id: ImageId
    revision: int = Field(gt=0, le=2147483647)
    name: Name
    fields: list[FieldChoice] = Field(min_length=1, max_length=24)
    protected_ids: list[ImageId] = Field(max_length=99)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if "\n" in value:
            raise ValueError("name")
        return _printable(value.strip())

    @model_validator(mode="after")
    def unique(self) -> Self:
        ids = [item.layer_id for item in self.fields if item.layer_id] + self.protected_ids
        roles = [item.role for item in self.fields if item.role != "text"]
        if len(ids) != len(set(ids)) or len(roles) != len(set(roles)):
            raise ValueError("duplicate_field")
        return self


class ApplyTemplate(StrictModel):
    request_id: RequestId
    base_version_id: ImageId


class BoundField(StrictModel):
    layer_id: ImageId
    role: Role
    added: bool
    movable: bool
    caption: Caption
    overrides: dict[Slot, Annotated[str, Field(min_length=1, max_length=4096)]]

    @field_validator("overrides")
    @classmethod
    def valid_values(cls, values: dict[Slot, str]) -> dict[Slot, str]:
        for value in values.values():
            _printable(value)
        return values


class TargetBox(StrictModel):
    x: float
    y: float
    width: float = Field(gt=0)
    height: float = Field(gt=0)


class TemplateBinding(StrictModel):
    schema_version: Literal[1] = 1
    id: ImageId
    name: Name
    engine: str = Field(min_length=1, max_length=64)
    fields: list[BoundField] = Field(min_length=1, max_length=24)
    protected_ids: list[ImageId] = Field(max_length=99)
    boxes: dict[Slot, dict[ImageId, TargetBox]]

    def extras(self) -> list[BoundField]:
        return [item for item in self.fields if item.added]
