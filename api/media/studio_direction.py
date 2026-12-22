"""A trial is a proposal for one saved placement. All frame numbers here are clip-relative."""

from dataclasses import dataclass
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from api.media.edit_protocol import EditTask, Mark
from api.media.studio_protocol import FPS, SIZES, Board, Coord, Cut, Fit, Frame, Id, Span, Strict, StudioError
from api.media.studio_recipe import Invocation

MAX_SECONDS = 12
MAX_ALTERNATIVES = 4
ADAPTER = "studio-shoot/1"
PAID = ("edit", "motion", "ideas")


class Keyframe(Strict):
    at: Frame
    x: Coord
    y: Coord
    zoom: int = Field(ge=100, le=250)


class Variant(Strict):
    prompt: str = Field(default="", max_length=1800, pattern=r"^[^\x00\r]*$")
    picture_id: Id | None = None
    caption: str | None = Field(default=None, min_length=1, max_length=280, pattern=r"^[^\x00\r]*$")


class Direction(Strict):
    revision_id: Id
    target_id: Id
    start: Frame = 0
    end: Span = 1
    frame: Frame = 0
    action: Literal["frame", "camera", "layout", "edit", "motion", "ideas"]
    model_id: Id | None = None
    variants: list[Variant] = Field(min_length=1, max_length=MAX_ALTERNATIVES)
    text_id: Id | None = None
    marks: list[Mark] = Field(default_factory=list, max_length=12)
    feather: int = Field(default=0, ge=0, le=64)
    mode: Literal["whole", "mask", "markup"] = "whole"
    reference_ids: list[Id] = Field(default_factory=list, max_length=3)
    first_id: Id | None = None
    last_id: Id | None = None
    use_last: bool = False
    resolution: Literal["480p", "720p"] = "480p"
    keys: list[Keyframe] = Field(default_factory=list, max_length=8)
    # Source alignment is a per-shot choice. Omit the centre to preserve existing proofs.
    crop: Coord = Field(default=500, exclude_if=lambda v: v == 500)
    language: Literal["en", "zh"] = "zh"
    skill: Invocation | None = Field(default=None, exclude_if=lambda ref: ref is None)

    @property
    def frames(self) -> int:
        return self.end - self.start

    @property
    def seconds(self) -> int:
        return max(4, (self.frames + FPS - 1) // FPS) if self.action == "motion" else 0

    @property
    def calls(self) -> int:
        return len(self.variants) if self.action in PAID else 0

    def input_ids(self) -> set[str]:
        return {k for k in [*self.reference_ids, self.first_id, self.last_id, *(v.picture_id for v in self.variants)] if k}

    def task(self, index: int = 0) -> EditTask:
        return EditTask(
            id=self.target_id, version_id=self.revision_id, mode="strict" if self.mode == "mask" else "guide", prompt=self.variants[index].prompt, marks=self.marks, feather_px=self.feather
        )

    def persist(self) -> dict[str, Any]:
        # Free-form directions and per-mark notes have a single in-memory lifetime.
        # Captions are editable board content and explicitly part of the deliverable.
        return self.model_dump(exclude={"skill": {"value"}, "variants": {"__all__": {"prompt"}}, "marks": {"__all__": {"note"}}})

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if not self.start <= self.frame < self.end or self.frames > MAX_SECONDS * FPS:
            raise ValueError("frame_range")
        if (self.action in PAID) != bool(self.model_id):
            raise ValueError("model")
        if self.action not in ("edit", "layout") and len(self.variants) != 1:
            raise ValueError("single_call")
        if self.action == "frame" and self.frames != 1:
            raise ValueError("single_frame")
        if self.action == "camera":
            times = [k.at for k in self.keys]
            if len(times) < 2 or times != sorted(set(times)) or times[0] != self.start or times[-1] != self.end - 1:
                raise ValueError("camera_keys")
        elif self.keys or self.crop != 500:
            raise ValueError("unexpected_camera")
        if self.action != "motion" and (self.first_id or self.last_id or self.use_last or self.resolution != "480p"):
            raise ValueError("motion_only")
        if (self.last_id and self.use_last) or (self.reference_ids and (self.last_id or self.use_last)):
            raise ValueError("reference_roles")
        if self.reference_ids and (self.action not in ("edit", "motion") or len(set(self.reference_ids)) != len(self.reference_ids) or self.first_id in self.reference_ids):
            raise ValueError("references")
        if bool(self.marks) != (self.mode != "whole") or (self.marks and self.action not in ("edit", "motion")):
            raise ValueError("markup")
        if (self.mode == "markup" and self.action != "edit") or (self.feather and self.mode != "mask"):
            raise ValueError("mask")
        if self.action == "motion" and any(m.note for m in self.marks):
            raise ValueError("local_mask")
        if self.text_id and self.action not in ("layout", "edit"):
            raise ValueError("text_layer")
        for i, v in enumerate(self.variants):
            if bool(v.prompt.strip()) != bool(self.calls) or (v.picture_id and self.action != "layout"):
                raise ValueError("variant")
            if bool(v.caption) != bool(self.text_id) or (v.caption and (not v.caption.strip() or v.caption.count("\n") > 10)):
                raise ValueError("caption")
            if self.action == "layout" and not (v.caption or v.picture_id):
                raise ValueError("empty_variant")
            if self.marks or self.action == "edit":
                self.task(i)
        return self


class Approval(Strict):
    direction: Direction
    proof: str = Field(pattern=r"^[0-9a-f]{64}$")
    max_calls: int = Field(ge=0, le=MAX_ALTERNATIVES)
    budget_micros: int | None = Field(default=None, ge=0, le=10**12)
    currency: Literal["CNY", "USD"] | None = None
    accept_metered: bool = False
    accept_unknown: bool = False
    acknowledge_previous: bool = False


@dataclass(frozen=True, slots=True)
class Target:
    track: Literal["v1", "board"]
    source: str | None
    size: tuple[int, int]
    offset: int
    length: int
    fit: Fit
    start: int


def locate(doc: Cut, target_id: str, *, read_only: bool = False) -> Target:
    position = 0
    for clip in doc.clips:
        if clip.id == target_id:
            if clip.locked and not read_only:
                raise StudioError("placement_locked", 409)
            if not clip.take_id:
                raise StudioError("source_missing", 404)
            return Target("v1", doc.selected()[clip.take_id], SIZES[doc.format], clip.in_frame, clip.frames, clip.fit, position)
        position += clip.frames
    for layer in doc.board.layers:
        if layer.id == target_id and layer.kind in ("image", "text"):
            if layer.locked and not read_only:
                raise StudioError("placement_locked", 409)
            if not layer.visible or not layer.opacity:
                raise StudioError("hidden_layer", 409)
            return Target("board", layer.asset_id, SIZES[doc.board.format], 0, 1, layer.fit, 0)
    raise StudioError("source_missing", 404)


def bind(doc: Cut, request: Direction) -> tuple[Target, set[str]]:
    target = locate(doc, request.target_id)
    if request.crop != 500 and target.fit != "cover":
        raise StudioError("camera_crop_fit")
    if request.end > target.length:
        raise StudioError("frame_range")
    ids = request.input_ids()
    if target.source:
        ids.add(target.source)
    if target.track == "v1":
        if request.text_id or request.action == "layout":
            raise StudioError("board_required")
        if request.action == "motion" and doc.format == "square":
            raise StudioError("motion_format")
        if request.action not in ("frame", "ideas"):
            if len(doc.clips) + (request.start > 0) + (request.end < target.length) > 2048:
                raise StudioError("sequence_limit")
            shot_id = next(c.shot_id for c in doc.clips if c.id == request.target_id)
            if len(next(s for s in doc.shots if s.id == shot_id).takes) >= 32:
                raise StudioError("take_limit")
    else:
        if request.action in ("motion", "camera", "frame") or (
            not target.source and (request.action != "layout" or request.text_id != request.target_id or any(v.picture_id for v in request.variants))
        ):
            raise StudioError("picture_required")
        if request.text_id:
            text = next((l for l in doc.board.layers if l.id == request.text_id and l.kind == "text"), None)
            if not text or text.locked or not text.visible or not text.opacity:
                raise StudioError("placement_locked", 409)
        if request.action == "layout":
            ids.update(l.asset_id for l in doc.board.layers if l.asset_id and l.visible and l.opacity)
    return target, ids


def variant_board(board: Board, request: Direction, index: int, image_id: str | None = None) -> Board:
    v = request.variants[index]
    copy = board.model_copy(deep=True)
    for layer in copy.layers:
        if layer.id == request.target_id and layer.kind == "image":
            layer.asset_id = image_id or v.picture_id or layer.asset_id
        if layer.id == request.text_id and v.caption:
            layer.text = v.caption
    return Board.model_validate(copy.model_dump())
