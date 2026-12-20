"""Resolve board geometry from an authorised parent, then use the same compositor as v1."""

import hashlib
import math
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageOps
from pydantic import ValidationError

from api.media.artwork_pixels import Load, PixelError, composite, decode, png
from api.media.artwork_protocol import IDENTITY, Canvas, Layer, Layers, Transform
from api.media.layout_backdrop import follow_subject
from api.media.layout_protocol import SIZES, Board, BoardId, DraftState
from api.media.template_pixels import TEMPLATE_ENGINE, collision, extra_layer
from api.media.template_protocol import TargetBox

LAYOUT_ENGINE = "layout-2"
SAFE = 0.05


@dataclass(frozen=True, slots=True)
class BoardResult:
    id: BoardId
    layers: Layers
    background: bytes
    result: bytes
    placements: list[dict[str, Any]]
    warnings: list[str]
    extra_sources: dict[str, bytes]
    overlap: str | None


def _key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _background(board: Board, raw: tuple[bytes, str] | None, expected: tuple[int, int] | None, originals: list[Layer], placed: list[Layer]) -> bytes:
    size = SIZES[board.id]
    if raw is None:
        with Image.new("RGBA", size, board.color) as solid:
            return png(solid)
    with decode(*raw, expected) as original:
        # A newly generated backdrop is an independent photo. Only the
        # original split background shares coordinates with the product.
        if expected and board.fit == "follow":
            aligned = follow_subject(original, size, originals, placed)
            if aligned is not None:
                with aligned:
                    return png(aligned)
        if board.fit == "contain":
            with ImageOps.contain(original, size, Image.Resampling.LANCZOS) as scaled, Image.new("RGBA", size, board.color) as matte:
                # Preserve the source's alpha wherever it covers the matte.
                matte.paste(scaled, (round((size[0] - scaled.width) * board.focus_x), round((size[1] - scaled.height) * board.focus_y)))
                return png(matte)
        with ImageOps.fit(original, size, Image.Resampling.LANCZOS, centering=(board.focus_x, board.focus_y)) as crop:
            return png(crop)


def _base(state: DraftState, board: Board, base: dict[str, Any], candidate: str | None, load: Load) -> tuple[Layer, list[Layer], tuple[bytes, str] | None, tuple[int, int] | None]:
    width, height = SIZES[board.id]
    bg = Layer(
        layer_id=_key("base/" + base.get("file_id", "")),
        source_file_id=_key("preview/" + board.id),
        z_index=0,
        mode="raster",
        visible=True,
        opacity=1,
        transform=IDENTITY,
        source_width=width,
        source_height=height,
        bounds=[0, 0, width, height],
    )
    if state.output:
        original, *items = state.output.layers
        bg.layer_id = original.layer_id
        bg.visible = True if candidate or board.fit == "solid" else original.visible
        bg.opacity = 1 if candidate or board.fit == "solid" else original.opacity
        if candidate:
            return bg, items, load(candidate), None
        if board.fit == "solid":
            return bg, items, None, None
        return bg, items, load(original.source_file_id), (original.source_width, original.source_height)
    if candidate or base["kind"] != "flat":
        raise PixelError("invalid_geometry")
    # A flat original stays editable as one undistorted raster over a new matte.
    file_id = base["file_id"]
    with decode(*load(file_id)) as image:
        w, h = image.size
    subject = Layer(
        layer_id=_key("original/" + file_id), z_index=1, source_file_id=file_id, mode="raster", visible=True, opacity=1, transform=IDENTITY, bounds=[0, 0, w, h], source_width=w, source_height=h
    )
    return bg, [subject], None, None


def _slot(state: DraftState, board: Board, item: Layer, pair: bool) -> tuple[float, float, float, float]:
    width, height = SIZES[board.id]
    if not state.output:
        return board.focus_x, board.focus_y, float(width), float(height)
    if pair:
        title = item.layer_id == state.headline_id
        if board.id == "wide":
            return (0.277, 0.48, width * 0.44, height * 0.58) if title else (0.727, 0.5, width * 0.40, height * 0.88)
        return (0.50, 0.166, width * 0.86, height * 0.195) if title else (0.50, 0.614, width * 0.845, height * 0.64)
    canvas = state.output.canvas
    t = item.transform
    left, top, right, bottom = item.bounds
    k = min(width / canvas.width, height / canvas.height) * 0.89
    x = 0.5 + (((left + right) / 2 + t.dx) - canvas.width / 2) * k / width
    y = 0.5 + (((top + bottom) / 2 + t.dy) - canvas.height / 2) * k / height
    return x, y, (right - left) * k * t.scale_x, (bottom - top) * k * t.scale_y


def _place(state: DraftState, board: Board, item: Layer, pair: bool) -> tuple[Layer, dict[str, Any], list[str]]:
    width, height = SIZES[board.id]
    left, top, right, bottom = item.bounds
    original_w, original_h = right - left, bottom - top
    t = item.transform
    x, y, box_width, box_height = _slot(state, board, item, pair)
    angle = math.radians(t.rotate_deg)
    c, s = abs(math.cos(angle)), abs(math.sin(angle))
    w, h = original_w * t.scale_x, original_h * t.scale_y
    extent_x, extent_y = w * c + h * s, w * s + h * c
    if state.template and state.output:
        # The saved box is absolute in this board. Never reflow a protected
        # product when a different caption is added or a visibility changes.
        anchor = state.template.boxes.get(board.id, {}).get(item.layer_id)
        if not anchor:
            raise PixelError("template_changed")
        x, y = anchor.x, anchor.y
        k = anchor.width * width / extent_x
        if abs(k * extent_y - anchor.height * height) > 0.01:
            raise PixelError("template_changed")
    elif not state.output:
        fit = max if board.fit == "cover" else min
        k = fit(width / w, height / h)
        x = (w * k / 2 + (width - w * k) * board.focus_x) / width
        y = (h * k / 2 + (height - h * k) * board.focus_y) / height
    elif pair:
        k = min(box_width / extent_x, box_height / extent_y)
    else:
        k = box_width / w
    pos = next((p for p in board.positions if p.layer_id == item.layer_id), None)
    scale = 1.0
    if pos:
        x, y, scale = pos.x, pos.y, pos.scale
        k *= scale
    # Only the nominal rectangle must be on the board. Put fractional positioning
    # and resizing into the transform to avoid cumulative rounding or distortion.
    cap = min(1, width / original_w, height / original_h)
    nominal_w, nominal_h = max(1, round(original_w * cap)), max(1, round(original_h * cap))
    output = item.model_copy(deep=True)
    output.bounds = [0, 0, nominal_w, nominal_h]
    output.transform = Transform(dx=x * width - nominal_w / 2, dy=y * height - nominal_h / 2, scale_x=w * k / nominal_w, scale_y=h * k / nominal_h, rotate_deg=t.rotate_deg)
    if output.text:
        output.text.size_px = max(1, round(output.text.size_px * cap))
        output.text.line_height_px = max(1, round(output.text.line_height_px * cap))
        if board.title is not None and item.layer_id == state.headline_id:
            output.text.value = board.title
        if state.template:
            field = next((f for f in state.template.fields if f.layer_id == item.layer_id), None)
            if field:
                output.text.value = field.overrides.get(board.id, field.caption.value)
    rx, ry = extent_x * k / width / 2, extent_y * k / height / 2
    margin = min(x - rx, y - ry, 1 - x - rx, 1 - y - ry)
    issues = []
    if output.visible and output.opacity and state.output:
        if margin < -0.000001:
            raise PixelError("layer_outside", item.layer_id)
        if margin < SAFE:
            issues.append("safe_area")
    return output, {"layer_id": item.layer_id, "x": x, "y": y, "scale": scale, "width": 2 * rx, "height": 2 * ry}, issues


def _pair(items: list[Layer], state: DraftState) -> set[str]:
    visible = [item for item in items if item.visible and item.opacity > 0]
    if len(visible) == 2 and any(item.layer_id == state.headline_id for item in visible) and sum(item.mode == "raster" for item in visible) == 1:
        return {item.layer_id for item in visible}
    return set()


def target_boxes(state: DraftState) -> dict[BoardId, dict[str, TargetBox]]:
    """Capture all positions before editable fields are added, including explicit overrides."""
    items = state.output.layers[1:] if state.output else []
    paired = _pair(items, state)
    result: dict[BoardId, dict[str, TargetBox]] = {}
    for board in state.boards:
        result[board.id] = {}
        for item in items:
            _, p, _ = _place(state, board, item, item.layer_id in paired)
            result[board.id][item.layer_id] = TargetBox(x=p["x"], y=p["y"], width=p["width"], height=p["height"])
    return result


def layout(state: DraftState, board: Board, base: dict[str, Any], candidate: str | None, load: Load, *, preview: bool = False) -> BoardResult:
    width, height = SIZES[board.id]
    try:
        bg, items, raw, expected = _base(state, board, base, candidate, load)
        paired = _pair(items, state)
        layers = [bg]
        placements = []
        warnings: set[str] = set()
        for item in items:
            result, position, issues = _place(state, board, item, item.layer_id in paired)
            layers.append(result)
            placements.append(position)
            warnings.update(issues)
        background = _background(board, raw, expected, items, layers[1:])
        extras: dict[str, bytes] = {}
        if state.template:
            if state.template.engine != TEMPLATE_ENGINE:
                raise PixelError("template_changed")
            free = sorted(set(range(1, 100)) - {layer.z_index for layer in layers})
            for field in state.template.extras():
                if not free:
                    raise PixelError("over_budget")
                layer, pos, blank = extra_layer(field, board, free.pop())
                layers.append(layer)
                placements.append(pos)
                extras[layer.layer_id] = blank
                if min(pos["x"] - pos["width"] / 2, 1 - pos["x"] - pos["width"] / 2, pos["y"] - pos["height"] / 2, 1 - pos["y"] - pos["height"] / 2) < SAFE:
                    warnings.add("safe_area")
        manifest = Layers(kind="layers", canvas=Canvas(width=width, height=height, unit="px", color_space="srgb"), layers=layers)
    except ValidationError:
        raise PixelError("invalid_geometry") from None

    temporary = {layer.source_file_id: extras[layer.layer_id] for layer in layers if layer.layer_id in extras}
    temporary[bg.source_file_id] = background

    def lookup(file: str) -> tuple[bytes, str]:
        return (temporary[file], "image/png") if file in temporary else load(file)

    canvas = composite(manifest, lookup, "thumbnail" if preview else "export")
    if canvas is None:
        raise PixelError("invalid_geometry")
    with canvas:
        with canvas.getchannel("A") as coverage:
            alpha = coverage.histogram()
        if alpha[0] == canvas.width * canvas.height:
            raise PixelError("empty_layout")
        if alpha[255] < canvas.width * canvas.height:
            warnings.add("transparent")
        data = png(canvas)
    overlap = collision(state.template, manifest, lookup) if state.template else None
    return BoardResult(board.id, manifest, background, data, placements, sorted(warnings), extras, overlap)
