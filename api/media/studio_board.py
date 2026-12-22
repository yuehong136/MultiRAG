"""Deterministic board output. Existing font registry keeps glyphs and versioned faces explicit."""

from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from math import cos, radians, sin
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from api.media.artwork_pixels import fonts
from api.media.studio_codec import photo, write_poster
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


def _place(canvas: Image.Image, tile: Image.Image, layer: Layer) -> None:
    x, y = layer.x * canvas.width / 1000, layer.y * canvas.height / 1000
    anchor = layer.pivot
    if not anchor or not anchor.angle:
        canvas.alpha_composite(tile, (round(x), round(y)))
        return
    # Invert one rotation about the local pin. Work in board pixels so that
    # a tile can rotate beyond its original bounds, including off-canvas pins.
    cx, cy = tile.width * anchor.x / 1000, tile.height * anchor.y / 1000
    dx, dy = x + cx, y + cy
    a = radians(anchor.angle)
    c, s = cos(a), sin(a)
    inverse = (c, s, cx - c * dx - s * dy, -s, c, cy + s * dx - c * dy)
    with tile.transform(canvas.size, Image.Transform.AFFINE, inverse, Image.Resampling.BICUBIC) as rotated:
        canvas.alpha_composite(rotated)


def _draw(canvas: Image.Image, layer: Layer, assets: dict[str, Path]) -> None:
    size = max(1, round(canvas.width * layer.width / 1000)), max(1, round(canvas.height * layer.height / 1000))
    with _tile(layer, size, assets) as tile:
        _place(canvas, tile, layer)


@contextmanager
def single_plane(board: Board, layer: Layer, assets: dict[str, Path]) -> Iterator[Image.Image]:
    """Clip to the board. Opacity stays editable in the target application."""
    with Image.new("RGBA", SIZES[board.format]) as plane:
        _draw(plane, layer.model_copy(update={"opacity": 100}), assets)
        yield plane


@contextmanager
def composite(board: Board, assets: dict[str, Path]) -> Iterator[Image.Image]:
    w, h = SIZES[board.format]
    with Image.new("RGBA", (w, h), board.color) as canvas:
        for layer in board.layers:
            if layer.visible and layer.opacity:
                _draw(canvas, layer, assets)
        yield canvas


def paint(board: Board, assets: dict[str, Path], destination: Path) -> None:
    with composite(board, assets) as canvas:
        canvas.save(destination, format="PNG")


def poster(board: Board, assets: dict[str, Path]) -> bytes:
    # Text layout, rotation about an off-canvas pivot and clipping use the original board coordinates.
    with composite(board, assets) as canvas, BytesIO() as buffer:
        write_poster(canvas, buffer)
        return buffer.getvalue()
