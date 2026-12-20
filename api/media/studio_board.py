"""Deterministic board output. Existing font registry keeps glyphs and versioned faces explicit."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from api.media.artwork_pixels import fonts
from api.media.studio_codec import photo
from api.media.studio_protocol import SIZES, Board, Layer, StudioError


def _tile(layer: Layer, size: tuple[int, int], assets: dict[str, Path]) -> Image.Image:
    w, h = size
    out = Image.new("RGBA", size, layer.color if layer.kind == "rect" else None)
    pen = ImageDraw.Draw(out)
    if layer.asset_id:
        with photo(assets[layer.asset_id]) as source:
            fit = ImageOps.contain if layer.fit == "contain" else ImageOps.fit
            with fit(source, size, Image.Resampling.LANCZOS) as fitted:
                out.alpha_composite(fitted, ((w - fitted.width) // 2, (h - fitted.height) // 2))
    elif layer.kind == "text":
        face = fonts().get(layer.font)
        if not face or any(ord(c) not in face.chars for c in layer.text if c != "\n"):
            raise StudioError("font_unavailable")
        font = ImageFont.truetype(face.path, layer.size, index=face.index)
        for i, line in enumerate(layer.text.split("\n")):
            if not line.strip():
                continue
            box = pen.textbbox((0, 0), line, font=font)
            top = round(i * layer.size * 1.2)
            if box[2] - box[0] > w or top + box[3] - box[1] > h:
                raise StudioError("caption_overflow")
            pen.text((-box[0], top - box[1]), line, font=font, fill=layer.color)
    elif layer.kind == "ink":
        pen.line([(round(x * w / 1000), round(y * h / 1000)) for x, y in layer.points], fill=layer.color, width=layer.size, joint="curve")
    if layer.opacity != 100:
        out.putalpha(out.getchannel("A").point(lambda c: c * layer.opacity / 100))
    return out


def paint(board: Board, assets: dict[str, Path], destination: Path) -> None:
    w, h = SIZES[board.format]
    with Image.new("RGBA", (w, h), board.color) as canvas:
        for layer in board.layers:
            if layer.visible and layer.opacity:
                with _tile(layer, (max(1, round(w * layer.width / 1000)), max(1, round(h * layer.height / 1000))), assets) as tile:
                    canvas.alpha_composite(tile, (round(layer.x * w / 1000), round(layer.y * h / 1000)))
        canvas.save(destination, format="PNG")
