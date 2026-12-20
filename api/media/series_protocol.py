"""Author-controlled text and placement only. File identity always comes from the server."""

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, field_validator, model_validator

from api.media.artwork_protocol import ImageId, RequestId, StrictModel, _printable
from api.media.layout_protocol import Digest, Fraction, Revision
from api.media.template_protocol import Slot

Use = Literal["original", "product", "background", "style", "composition"]


def _alias(value: str) -> str:
    if "\n" in value:
        raise ValueError("invalid_alias")
    return _printable(value.strip())


def _draft(value: str) -> str:
    # Keep incomplete rows editable. The planner reports their own missing fields.
    if any(not c.isprintable() and c != "\n" for c in value):
        raise ValueError("invalid_value")
    return value


Alias = Annotated[str, Field(min_length=1, max_length=80), AfterValidator(_alias)]
Text = Annotated[str, Field(max_length=4096), AfterValidator(_draft)]


class Placement(StrictModel):
    x: Fraction
    y: Fraction
    scale: float = Field(ge=0.1, le=4)


class Changes(StrictModel):
    values: dict[ImageId, Text] = Field(default_factory=dict, max_length=24)
    positions: dict[ImageId, Placement] = Field(default_factory=dict, max_length=99)
    visibility: dict[ImageId, bool] = Field(default_factory=dict, max_length=99)


class DataRow(Changes):
    id: ImageId
    alias: Alias
    selected: list[Slot] = Field(max_length=3)
    overrides: dict[Slot, Changes] = Field(default_factory=dict)
    background_id: ImageId | None = None
    # Template layer ID -> pinned project asset ID, never an arbitrary file ID.
    products: dict[ImageId, ImageId] = Field(default_factory=dict, max_length=12)

    @field_validator("selected")
    @classmethod
    def unique(cls, value: list[Slot]) -> list[Slot]:
        if len(set(value)) != len(value):
            raise ValueError("duplicate_format")
        return value

    def assets(self) -> set[str]:
        return set(self.products.values()) | ({self.background_id} if self.background_id else set())


class Sheet(StrictModel):
    schema_version: Literal[1] = 1
    name: Alias
    rows: list[DataRow] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({row.id for row in self.rows}) != len(self.rows):
            raise ValueError("duplicate_row")
        return self


class NewSeries(StrictModel):
    request_id: RequestId
    template_id: ImageId
    # Optional data to save a separate copy after a conflict.
    sheet: Sheet | None = None


class SaveSheet(StrictModel):
    sheet: Sheet


class CheckRow(StrictModel):
    revision: Revision
    row_id: ImageId


class StartRun(StrictModel):
    revision: Revision
    request_id: RequestId
    plans: dict[ImageId, Annotated[str, Field(min_length=32, max_length=2048)]] = Field(min_length=1, max_length=10)
    max_calls: Literal[0]


class RetryRow(StrictModel):
    request_id: RequestId
    row_id: ImageId
    max_calls: Literal[0]


class SeriesPack(StrictModel):
    manifest_digest: Digest
    format: Literal["zip", "png"] = "zip"
    version_ids: list[ImageId] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def one_png(self) -> Self:
        if self.format == "png" and len(self.version_ids) != 1:
            raise ValueError("single_image")
        return self

    @field_validator("version_ids")
    @classmethod
    def unique(cls, ids: list[str]) -> list[str]:
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate_export")
        return ids


class AddAsset(StrictModel):
    request_id: RequestId
    artwork_id: ImageId
    version_id: ImageId
    layer_id: ImageId | None = None
    role: Use
