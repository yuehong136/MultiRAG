"""Place new text over a board and check final-size glyph coverage, including rotated cutouts."""

import hashlib
import time
from typing import Any

from PIL import Image, ImageChops

from api.media.artwork_pixels import Load, PixelError, _place, caption_image, decode, png
from api.media.artwork_protocol import Layer, Layers, Transform
from api.media.layout_protocol import SIZES, Board
from api.media.template_protocol import BoundField, TemplateBinding

TEMPLATE_ENGINE = "template-1"
OVERLAP = "text_overlap"


def extra_layer(field: BoundField, board: Board, depth: int) -> tuple[Layer, dict[str, Any], bytes]:
    width, height = SIZES[board.id]
    title = field.role == "headline"
    wide = board.id == "wide"
    w, h = round(width * (0.43 if wide else 0.86)), field.caption.line_height_px
    x = 0.27 if wide else 0.5
    y = (0.22 if wide else 0.145) if title else 0.9
    position = next((p for p in board.positions if p.layer_id == field.layer_id), None)
    scale = 1.0
    if position:
        x, y, scale = position.x, position.y, position.scale
    caption = field.caption.model_copy(update={"value": field.overrides.get(board.id, field.caption.value)})
    if min(x, 1 - x) < w * scale / width / 2 - 1e-6 or min(y, 1 - y) < h * scale / height / 2 - 1e-6:
        raise PixelError("layer_outside", field.layer_id)
    # This ID exists only inside the compositor, like the transient board matte.
    # Delivery replaces it with a read-back, owner-scoped source before publishing.
    source = hashlib.sha256(f"caption/{field.layer_id}/{board.id}".encode()).hexdigest()[:32]
    layer = Layer(
        layer_id=field.layer_id,
        z_index=depth,
        source_file_id=source,
        source_width=w,
        source_height=h,
        bounds=[0, 0, w, h],
        transform=Transform(dx=x * width - w / 2, dy=y * height - h / 2, scale_x=scale, scale_y=scale, rotate_deg=0),
        mode="text",
        visible=True,
        opacity=1,
        text=caption,
    )
    with Image.new("RGBA", (w, h)) as empty:
        raw = png(empty)
    return layer, {"layer_id": field.layer_id, "x": x, "y": y, "scale": scale, "width": w * scale / width, "height": h * scale / height}, raw


def _coverage(layer: Layer, size: tuple[int, int], load: Load) -> Image.Image:
    with Image.new("RGBA", size) as mask:
        if layer.text:
            left, top, right, bottom = layer.bounds
            with caption_image(layer.text, right - left, bottom - top) as text:
                _place(mask, text, layer, (1.0, 1.0))
        else:
            with decode(*load(layer.source_file_id), (layer.source_width, layer.source_height)) as original:
                _place(mask, original, layer, (1.0, 1.0))
        # Ignore the faint antialiasing fringe. Never infer coverage from a layer rectangle.
        with mask.getchannel("A") as alpha:
            return alpha.point([0] * 16 + [255] * 240)


def collision(binding: TemplateBinding, manifest: Layers, load: Load) -> str | None:
    size = (manifest.canvas.width, manifest.canvas.height)
    visible = [layer for layer in manifest.layers if layer.visible and layer.opacity]
    text = [layer for layer in visible if layer.text]
    if not text:
        return None
    # Overlap is symmetric. Accumulate fixed captions first so the reported
    # layer can be edited, independent of the order used to paint the artwork.
    editable = {field.layer_id: 2 if field.movable else 1 for field in binding.fields}
    text.sort(key=lambda layer: editable.get(layer.layer_id, 0))
    deadline = time.monotonic() + 45
    fixed = [layer for layer in visible if layer.layer_id in binding.protected_ids]
    with Image.new("L", size) as occupied:
        for layer in [*fixed, *text]:
            if time.monotonic() > deadline:
                raise PixelError("render_timeout")
            with _coverage(layer, size, load) as ink:
                if layer.text:
                    with ImageChops.multiply(occupied, ink) as overlap:
                        if overlap.getbbox():
                            return layer.layer_id
                occupied.paste(255, mask=ink)
    return None
