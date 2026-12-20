"""Resolve one cell without mutating the pinned template, its siblings or their overrides."""

import math
from dataclasses import dataclass

from api.media.artwork_pixels import PixelError
from api.media.artwork_protocol import Transform
from api.media.layout_protocol import SIZES, Board, DraftState, Position
from api.media.series_protocol import Changes, DataRow
from api.media.template_protocol import Slot


@dataclass(frozen=True, slots=True)
class Product:
    file_id: str
    width: int
    height: int


def decoration_ids(template: DraftState) -> set[str]:
    if not template.output:
        return set()
    return {layer.layer_id for layer in template.output.layers if layer.z_index and not layer.text and layer.opacity and layer.layer_id not in template.locked}


def validate_row(template: DraftState, row: DataRow) -> None:
    if not template.template:
        raise PixelError("template_changed")
    fields = {field.layer_id for field in template.template.fields}
    swappable = decoration_ids(template)
    movable = swappable | {field.layer_id for field in template.template.fields if field.movable}
    if not row.products.keys() <= swappable or (row.background_id and not template.output):
        raise PixelError("template_locked")
    for scope in [row, *row.overrides.values()]:
        if not scope.values.keys() <= fields or not scope.visibility.keys() <= swappable or not scope.positions.keys() <= movable:
            raise PixelError("template_locked")


def resolve(template: DraftState, row: DataRow, slot: Slot) -> Changes:
    if not template.template:
        raise PixelError("template_changed")
    defaults = {field.layer_id: field.overrides.get(slot, field.caption.value) for field in template.template.fields}
    cell = row.overrides.get(slot, Changes())
    return Changes(
        values=defaults | row.values | cell.values,
        positions=row.positions | cell.positions,
        visibility=row.visibility | cell.visibility,
    )


def _fit(state: DraftState, slot: Slot, layer_id: str, image: Product) -> None:
    # Fit the new original inside the frozen rotated box without stretching it.
    if not state.output or not state.template:
        raise PixelError("template_changed")
    layer = next(item for item in state.output.layers if item.layer_id == layer_id)
    target = state.template.boxes[slot][layer_id]
    width, height = SIZES[slot]
    w, h = image.width, image.height
    scale = min(1, state.output.canvas.width / w, state.output.canvas.height / h)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    angle = math.radians(layer.transform.rotate_deg)
    c, s = abs(math.cos(angle)), abs(math.sin(angle))
    extent_x, extent_y = w * c + h * s, w * s + h * c
    k = min(target.width * width / extent_x, target.height * height / extent_y)
    target.width, target.height = extent_x * k / width, extent_y * k / height
    layer.transform = Transform(dx=0, dy=0, scale_x=w * scale / nw, scale_y=h * scale / nh, rotate_deg=layer.transform.rotate_deg)
    layer.bounds = [0, 0, nw, nh]
    layer.source_width, layer.source_height, layer.source_file_id = w, h, image.file_id
    # Replacement is allowed here, but the delivered product still participates
    # in the same full-resolution text collision test as a protected original.
    state.template.protected_ids.append(layer_id)


def bind(template: DraftState, row: DataRow, slot: Slot, products: dict[str, Product]) -> tuple[DraftState, Board]:
    validate_row(template, row)
    effective = resolve(template, row, slot)
    state = template.model_copy(deep=True)
    if not state.template:
        raise PixelError("template_changed")
    for field in state.template.fields:
        value = effective.values[field.layer_id]
        if not value.strip():
            raise PixelError("field_required", field.layer_id)
        field.caption.value = value
        field.overrides = {}
    if state.output:
        for layer in state.output.layers:
            key = layer.layer_id
            if key in row.products:
                _fit(state, slot, key, products[row.products[key]])
                layer.visible = True
            if key in effective.visibility:
                layer.visible = effective.visibility[key]
    for item in state.boards:
        item.selected = item.id == slot
    board = next(item for item in state.boards if item.id == slot)
    board.positions = [Position(layer_id=key, **value.model_dump()) for key, value in effective.positions.items()]
    return state, board
