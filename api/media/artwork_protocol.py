"""The v1 wire contract. Never derive parentage, coordinates or fonts from untrusted hints."""

from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ImageId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$", max_length=32)]
RequestId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{8,96}$")]
Dimension = Annotated[int, Field(gt=0, le=32768)]
Offset = Annotated[float, Field(ge=-32768, le=32768)]
Scale = Annotated[float, Field(ge=0.01, le=16)]
MAX_MANIFEST = 256 * 1024
MAX_PIXELS = 36_000_000
MAX_TOTAL_PIXELS = 128_000_000


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class VersionInput(StrictModel):
    role: Literal["base", "reference"]
    file_id: ImageId
    version_id: ImageId | None


class ArtworkContext(StrictModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    operation: Literal["generate", "edit", "mask", "split"]
    artwork_id: ImageId | None
    parent_version_id: ImageId | None
    inputs: list[VersionInput] = Field(max_length=16)

    @model_validator(mode="after")
    def check_lineage(self) -> Self:
        base = self.operation != "generate"
        if (base and not self.inputs) or (self.operation == "split" and len(self.inputs) != 1):
            raise ValueError("inputs")
        for i, item in enumerate(self.inputs):
            if (item.role == "base") != (base and i == 0):
                raise ValueError("inputs.role")
        if self.parent_version_id and (not self.artwork_id or not base or self.inputs[0].version_id != self.parent_version_id):
            raise ValueError("parent_version_id")
        if base and self.inputs[0].version_id != self.parent_version_id:
            raise ValueError("inputs.version_id")
        return self


class Transform(StrictModel):
    dx: Offset
    dy: Offset
    scale_x: Scale
    scale_y: Scale
    rotate_deg: float = Field(ge=-180, le=180)


IDENTITY = Transform(dx=0, dy=0, scale_x=1, scale_y=1, rotate_deg=0)


def _printable(value: str) -> str:
    if not value.strip() or any(not c.isprintable() and c != "\n" for c in value):
        raise ValueError("invalid_text")
    return value


class Caption(StrictModel):
    value: str = Field(min_length=1, max_length=4096)
    font_key: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    size_px: int = Field(ge=1, le=2048)
    line_height_px: int = Field(ge=1, le=4096)
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    align: Literal["left", "center", "right"]

    _check_value = field_validator("value")(_printable)


class LayerPreview(StrictModel):
    text: Caption | None = None


class Canvas(StrictModel):
    width: Dimension
    height: Dimension
    unit: Literal["px"]
    color_space: Literal["srgb"]


class Layer(StrictModel):
    layer_id: ImageId
    z_index: int = Field(ge=0, le=99)
    source_file_id: ImageId
    source_width: Dimension
    source_height: Dimension
    bounds: list[Annotated[int, Field(ge=0, le=32768)]] = Field(min_length=4, max_length=4)
    visible: bool
    opacity: float = Field(ge=0, le=1)
    transform: Transform
    mode: Literal["raster", "text"]
    text: Caption | None = None

    @model_validator(mode="after")
    def check_layer(self) -> Self:
        if (self.mode == "text") != (self.text is not None) or ("text" in self.model_fields_set and not self.text):
            raise ValueError("text")
        if self.z_index == 0 and (self.transform != IDENTITY or self.mode != "raster"):
            raise ValueError("background")
        return self

    def source(self) -> tuple[Any, ...]:
        return self.source_file_id, self.source_width, self.source_height, self.bounds, self.z_index == 0


class Layers(StrictModel):
    kind: Literal["layers"]
    canvas: Canvas
    layers: list[Layer] = Field(min_length=2, max_length=100)

    @model_validator(mode="after")
    def check_geometry(self) -> Self:
        width, height = self.canvas.width, self.canvas.height
        depths = {item.z_index for item in self.layers}
        if len(depths) != len(self.layers) or 0 not in depths or len({item.layer_id for item in self.layers}) != len(self.layers):
            raise ValueError("layer_identity")
        total = 0
        for item in self.layers:
            left, top, right, bottom = item.bounds
            if not (0 <= left < right <= width and 0 <= top < bottom <= height):
                raise ValueError("bounds")
            if not item.z_index and (item.bounds != [0, 0, width, height] or (item.source_width, item.source_height) != (width, height)):
                raise ValueError("background")
            area = item.source_width * item.source_height
            total += area
            if max(area, width * height) > MAX_PIXELS or total > MAX_TOTAL_PIXELS:
                raise ValueError("over_budget")
        if sum(len(item.text.value) for item in self.layers if item.text) > 16384:
            raise ValueError("text_limit")
        self.layers.sort(key=lambda item: item.z_index)
        return self

    def preserves(self, parent: "Layers") -> bool:
        return self.canvas == parent.canvas and {item.layer_id: item.source() for item in self.layers} == {item.layer_id: item.source() for item in parent.layers}


def split_output(images: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist a whole set, including when it cannot safely be overlaid."""
    files = {"kind": "files", "file_ids": [item["id"] for item in images]}
    if images and images[0].get("layer_problem") in ("unsupported_format", "invalid_geometry", "over_budget"):
        return {**files, "reason": images[0]["layer_problem"]}
    if len(images) < 2 or not all(isinstance(item.get("layer"), dict) for item in images):
        return {**files, "reason": "missing_geometry"}
    try:
        layers = [
            Layer(
                layer_id=uuid4().hex,
                source_file_id=item["id"],
                source_width=item["width"],
                source_height=item["height"],
                bounds=item["layer"]["bounds"],
                z_index=item["layer"]["z_index"],
                mode="raster",
                visible=True,
                opacity=1,
                transform=IDENTITY,
            )
            for item in images
        ]
        base = next(item for item in layers if not item.z_index)
        canvas = Canvas(width=base.source_width, height=base.source_height, unit="px", color_space="srgb")
        return Layers(kind="layers", canvas=canvas, layers=layers).model_dump(exclude_none=True)
    except (KeyError, StopIteration, TypeError, ValidationError) as exc:
        return {**files, "reason": "over_budget" if "over_budget" in str(exc) or "less_than_equal" in str(exc) else "invalid_geometry"}


class Compose(StrictModel):
    request_id: RequestId
    parent_version_id: ImageId
    operation: Literal["compose"]
    output: Layers


class Import(StrictModel):
    request_id: RequestId
    batch_id: ImageId
    output_index: int = Field(ge=0, le=99)


class Patch(StrictModel):
    request_id: RequestId
    title: str | None = Field(default=None, max_length=160)
    primary_version_id: ImageId | None = None

    @model_validator(mode="after")
    def check_change(self) -> Self:
        if "title" in self.model_fields_set:
            if self.title is None or "\n" in self.title:
                raise ValueError("title")
            self.title = _printable(self.title).strip()
        elif "primary_version_id" not in self.model_fields_set:
            raise ValueError("empty_patch")
        return self


class Render(StrictModel):
    request_id: RequestId
    purpose: Literal["thumbnail", "export", "video_frame"]
    format: Literal["png"]


class Favorite(StrictModel):
    favorite: bool


class Search(StrictModel):
    text: str | None = Field(default=None, max_length=160)
    source: Literal["studio", "chat"] | None = None
    model_id: ImageId | None = None
    favorite: bool | None = None
    since: AwareDatetime | None = Field(default=None, alias="from")
    until: AwareDatetime | None = None
    cursor: str | None = Field(default=None, max_length=1024)
    limit: int = Field(default=20, ge=1, le=50)

    @field_validator("since", "until", mode="before")
    @classmethod
    def as_datetime(cls, value: Any) -> Any:
        return datetime.fromisoformat(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def check_filters(self) -> Self:
        if self.since and self.until and self.since >= self.until:
            raise ValueError("until")
        if self.text and any(not c.isprintable() for c in self.text):
            raise ValueError("text")
        return self
