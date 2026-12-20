"""Resolve a template from trusted draft content. Instances expose values, never asset replacement."""

import json
from typing import Any
from uuid import uuid4

from api.media.artwork_pixels import PixelError, fonts
from api.media.artwork_protocol import MAX_MANIFEST
from api.media.layout_pixels import target_boxes
from api.media.layout_protocol import DraftState
from api.media.template_pixels import TEMPLATE_ENGINE
from api.media.template_protocol import BoundField, NewTemplate, TemplateBinding


def freeze(state: DraftState, key: str, command: NewTemplate) -> DraftState:
    if state.template:
        raise PixelError("template_source")
    objects = {item.layer_id: item for item in state.output.layers if item.z_index and item.visible and item.opacity} if state.output else {}
    if any(i not in objects or objects[i].text for i in command.protected_ids):
        raise PixelError("template_source")
    frozen = state.model_copy(deep=True)
    fields: list[BoundField] = []
    for spec in command.fields:
        item = objects.get(spec.layer_id or "")
        if spec.layer_id and (not item or not item.text):
            raise PixelError("template_source")
        caption = item.text if item else spec.caption
        if not caption or caption.font_key not in fonts():
            raise PixelError("font_unavailable")
        overrides = {b.id: b.title for b in state.boards if b.title is not None and item and item.layer_id == state.headline_id}
        fields.append(BoundField(layer_id=item.layer_id if item else uuid4().hex, role=spec.role, added=item is None, movable=spec.movable, caption=caption.model_copy(deep=True), overrides=overrides))
    binding = TemplateBinding(id=key, name=command.name, engine=TEMPLATE_ENGINE, fields=fields, protected_ids=command.protected_ids, boxes=target_boxes(state))
    if (len(state.output.layers) if state.output else 2) + len(binding.extras()) > 100:
        raise PixelError("over_budget")
    movable = {f.layer_id for f in fields if f.movable}
    fixed = [i for i, item in objects.items() if i in binding.protected_ids or (item.text and i not in movable)]
    frozen.locked = fixed
    frozen.template = binding
    for board in frozen.boards:
        # The saved positions are already baked into the target boxes. New
        # overrides are deltas from those boxes, so resetting is lossless.
        board.positions = []
    return frozen


def _fixed(state: DraftState) -> dict[str, Any]:
    """Compare all attributes except explicitly fillable fields and placement overrides."""
    fixed = state.model_dump()
    binding = fixed["template"]
    for field in binding["fields"]:
        field["caption"].pop("value")
        field.pop("overrides")
    for board in fixed["boards"]:
        for key in ("positions", "selected", "fit", "color", "focus_x", "focus_y"):
            board.pop(key)
    return fixed


def validate_fill(original: DraftState, incoming: DraftState) -> None:
    if not original.template or not incoming.template or _fixed(original) != _fixed(incoming):
        raise PixelError("template_locked")
    fixed = set(original.locked) | {item.layer_id for item in original.template.fields if not item.movable}
    if any(p.layer_id in fixed for board in incoming.boards for p in board.positions):
        raise PixelError("template_locked")


def check_size(content: dict[str, Any]) -> None:
    # Leave room for the request envelope when the client round-trips this snapshot.
    if len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()) > MAX_MANIFEST - 2048:
        raise PixelError("over_budget")
