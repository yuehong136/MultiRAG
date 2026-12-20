"""Bounded v1 compositor. All geometry is expressed in oriented canvas pixels."""

import hashlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps, __version__

from api.media.artwork_protocol import MAX_PIXELS, Caption, Layer, Layers
from api.media.video_frames import video_frame
from common.video_protocol import MAX_FRAME_BYTES

RENDERER = f"rgba-v1-pillow-{__version__}"
MAX_BYTES = 128 * 1024 * 1024
MAX_OUTPUT = 64 * 1024 * 1024
MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
Load = Callable[[str], tuple[bytes, str]]


class PixelError(ValueError):
    """Only stable, non-content-bearing codes may cross the rendering boundary."""

    def __init__(self, code: str, layer_id: str | None = None) -> None:
        super().__init__(code)
        self.layer_id = layer_id


@dataclass(frozen=True)
class Font:
    key: str
    family: str
    path: str
    index: int
    chars: frozenset[int]


@lru_cache(maxsize=1)
def fonts() -> dict[str, Font]:
    # Fixed local faces. A changed font file gets a new key, never a silent substitution.
    choices = (
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
        ("/System/Library/Fonts/STHeiti Medium.ttc", 1),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0),
        ("/System/Library/Fonts/Supplemental/Arial.ttf", 0),
    )
    result = {}
    for path, index in choices:
        if not Path(path).is_file():
            continue
        try:
            from fontTools.ttLib import TTFont

            with TTFont(path, fontNumber=index, lazy=True) as font:
                chars = frozenset(font.getBestCmap())
            with Path(path).open("rb") as fp:
                key = f"sans_{index}_{hashlib.file_digest(fp, 'sha256').hexdigest()[:16]}"
            face = ImageFont.truetype(path, 16, index=index)
            result[key] = Font(key, face.getname()[0] or key, path, index, chars)
        except (ImportError, OSError, ValueError, TypeError):
            continue
    return result


def caption_image(caption: Caption, width: int, height: int) -> Image.Image:
    face = fonts().get(caption.font_key)
    if not face:
        raise PixelError("font_unavailable")
    if any(ord(c) not in face.chars for c in caption.value if c != "\n"):
        raise PixelError("unsupported_glyph")
    lines = caption.value.split("\n")
    line_height = caption.line_height_px
    top = (height - len(lines) * line_height) / 2
    if top < 0:
        raise PixelError("text_overflow")
    font = ImageFont.truetype(face.path, caption.size_px, index=face.index, layout_engine=ImageFont.Layout.BASIC)
    image = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(image)
    for line in lines:
        left, y, right, bottom = font.getbbox(line)
        ink_w, ink_h = right - left, bottom - y
        if ink_w > width or ink_h > line_height:
            raise PixelError("text_overflow")
        x = {"left": 0, "center": (width - ink_w) / 2, "right": width - ink_w}[caption.align]
        draw.text((round(x - left), round(top + (line_height - ink_h) / 2 - y)), line, font=font, fill=caption.color)
        top += line_height
    return image


def decode(data: bytes, mime: str, expected: tuple[int, int] | None = None) -> Image.Image:
    if len(data) > MAX_BYTES:
        raise PixelError("over_budget")
    try:
        with Image.open(BytesIO(data), formats=tuple(MIMES)) as raw:
            if MIMES.get(raw.format or "") != mime or getattr(raw, "is_animated", False):
                raise PixelError("unsupported_format")
            if max(raw.size) > 32768 or raw.width * raw.height > MAX_PIXELS:
                raise PixelError("over_budget")
            if raw.getexif().get(274, 1) not in range(1, 9):
                raise PixelError("invalid_geometry")
            ImageOps.exif_transpose(raw, in_place=True)
            if expected and raw.size != expected:
                raise PixelError("invalid_geometry")
            rgba = raw.convert("RGBA")
            rgba.info.clear()
            return rgba
    except PixelError:
        raise
    except (OSError, ValueError, TypeError, SyntaxError, OverflowError, Image.DecompressionBombError):
        raise PixelError("unsupported_format") from None


def _place(canvas: Image.Image, source: Image.Image, layer: Layer, ratio: tuple[float, float]) -> None:
    # Inverse sample only the clipped destination. Even a 16x zoom cannot
    # allocate a 16x intermediate image. Pillow filters RGBA in premultiplied alpha.
    left, top, right, bottom = layer.bounds
    t = layer.transform
    rx, ry = ratio
    cx, cy = (left + right) / 2 + t.dx, (top + bottom) / 2 + t.dy
    w, h = (right - left) * t.scale_x, (bottom - top) * t.scale_y
    angle = math.radians(t.rotate_deg)
    c, s = math.cos(angle), math.sin(angle)
    # Cardinal angles must land exactly on half-open pixel boundaries.
    c = 0.0 if abs(c) < 1e-12 else c
    s = 0.0 if abs(s) < 1e-12 else s
    rad_x = (abs(c) * w + abs(s) * h) / 2
    rad_y = (abs(s) * w + abs(c) * h) / 2
    x = max(0, math.floor((cx - rad_x) * rx))
    y = max(0, math.floor((cy - rad_y) * ry))
    out_w = min(canvas.width, math.ceil((cx + rad_x) * rx)) - x
    out_h = min(canvas.height, math.ceil((cy + rad_y) * ry)) - y
    if out_w <= 0 or out_h <= 0 or layer.opacity == 0:
        return
    ux, uy = source.width / w, source.height / h
    ox, oy = x / rx - cx, y / ry - cy
    affine = (ux * c / rx, ux * s / ry, source.width / 2 + ux * (c * ox + s * oy), -uy * s / rx, uy * c / ry, source.height / 2 + uy * (-s * ox + c * oy))
    with source.transform((out_w, out_h), Image.Transform.AFFINE, affine, resample=Image.Resampling.BICUBIC) as tile:
        if layer.opacity != 1:
            tile.putalpha(tile.getchannel("A").point([round(i * layer.opacity) for i in range(256)]))
        canvas.alpha_composite(tile, (x, y))


def _size(width: int, height: int, purpose: str) -> tuple[int, int]:
    limit = {"thumbnail": 480, "video_frame": 2048}.get(purpose, 32768)
    ratio = min(1, limit / max(width, height))
    return max(1, round(width * ratio)), max(1, round(height * ratio))


def composite(output: Layers, load: Load, purpose: str) -> Image.Image | None:
    width, height = output.canvas.width, output.canvas.height
    size = _size(width, height, purpose)
    canvas = None if purpose == "validate" else Image.new("RGBA", size)
    deadline = time.monotonic() + 45
    total = 0
    for item in output.layers:
        if time.monotonic() > deadline:
            raise PixelError("render_timeout")
        raw, mime = load(item.source_file_id)
        total += len(raw)
        if total > MAX_BYTES:
            raise PixelError("over_budget")
        with decode(raw, mime, (item.source_width, item.source_height)) as source:
            if item.text:
                left, top, right, bottom = item.bounds
                try:
                    with caption_image(item.text, right - left, bottom - top) as text:
                        if canvas and item.visible:
                            _place(canvas, text, item, (size[0] / width, size[1] / height))
                except PixelError as exc:
                    raise PixelError(str(exc), item.layer_id) from None
            elif canvas and item.visible:
                _place(canvas, source, item, (size[0] / width, size[1] / height))
    return canvas


def png(image: Image.Image) -> bytes:
    out = BytesIO()
    image.save(out, "PNG", compress_level=5)
    if out.tell() > MAX_OUTPUT:
        raise PixelError("over_budget")
    return out.getvalue()


def render(output: dict[str, Any], load: Load, purpose: str) -> tuple[bytes, int, int]:
    canvas: Image.Image | None
    if output["kind"] == "flat":
        canvas = decode(*load(output["file_id"]))
        canvas.thumbnail(_size(*canvas.size, purpose), Image.Resampling.LANCZOS)
    elif output["kind"] == "layers":
        canvas = composite(Layers.model_validate(output), load, purpose)
    else:
        raise PixelError("files_only")
    if canvas is None:
        raise PixelError("invalid_geometry")
    with canvas:
        data = png(canvas)
        if purpose == "video_frame":
            while len(data) > MAX_FRAME_BYTES and max(canvas.size) > 512:
                canvas.thumbnail((round(canvas.width * 0.8) or 1, round(canvas.height * 0.8) or 1), Image.Resampling.LANCZOS)
                data = png(canvas)
            video_frame(data)
        return data, canvas.width, canvas.height
