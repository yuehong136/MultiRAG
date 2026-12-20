"""Render bounded vector instructions in source space. Guide overlays never become masks."""

import hashlib
import math
from contextlib import nullcontext
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

from api.media.artwork_pixels import PixelError, decode, png
from api.media.edit_protocol import GRID, EditTask, Mark
from common.image_providers import GeneratedImage, ImageResult, InputImage

MAX_SOURCE_PIXELS = 16_777_216
Size = tuple[int, int]
Part = tuple[str, bytes, str]
RED = (232, 44, 59, 255)
WHITE = (255, 255, 255, 255)


def _address(mark: Mark, source: Size) -> list[Size]:
    w, h = source
    # Box ends are exclusive, other coordinates address pixel centres.
    points = [(min(w - 1, p.x * w // GRID), min(h - 1, p.y * h // GRID)) for p in mark.points]
    if mark.kind == "box":
        points[-1] = (math.ceil(mark.points[-1].x * w / GRID) - 1, math.ceil(mark.points[-1].y * h / GRID) - 1)
    return points


def _diameter(mark: Mark, size: Size) -> int:
    return max(1, round(mark.width * min(size) / GRID))


def overlap(task: EditTask) -> bool:
    # A conservative warning for intersecting target extents. Erasing is intentional.
    areas: list[tuple[int, int, int, int]] = []
    for mark in task.marks:
        if mark.kind == "erase":
            continue
        xs, ys = zip(*[(p.x, p.y) for p in mark.points], strict=True)
        margin = mark.width // 2 if mark.kind == "brush" else 165 if mark.kind == "pin" else 0
        left, top, right, bottom = min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin
        if any(left <= r and right >= l and top <= b and bottom >= t for l, t, r, b in areas):
            return True
        areas.append((left, top, right, bottom))
    return False


def instructions(task: EditTask) -> str:
    message = task.prompt.strip()
    notes = []
    if task.method() == "whole":
        if not message:
            raise PixelError("prompt_required")
        return message
    for i, mark in enumerate(task.marks, 1):
        if mark.kind == "erase":
            continue
        if not mark.note.strip() and not message:
            raise PixelError("note_required")
        target = mark.points[-1] if mark.kind == "arrow" else mark.points[0]
        label = f"{i}. {mark.kind} at ({target.x / 100:.2f}%, {target.y / 100:.2f}%)"
        if mark.kind == "box":
            stop = mark.points[1]
            label += f" to ({stop.x / 100:.2f}%, {stop.y / 100:.2f}%)"
        notes.append(label + (": " + mark.note.strip() if mark.note.strip() else ""))
    if not notes:
        raise PixelError("selection_empty")
    prefix = (
        "Use the numbered red annotations only as location guides. Do not draw the guide marks, labels or numbers in the result."
        if task.mode == "guide"
        else "Edit only the transparent mask regions. Keep the image registered to the original, without scaling, cropping or shifting."
    )
    return "\n".join(x for x in [prefix, "Keep everything else unchanged. Coordinates are relative to the top left.", message, *notes] if x)


def _stroke(draw: ImageDraw.ImageDraw, points: list[Size], width: int, fill: Any) -> None:
    if len(points) > 1:
        draw.line(points, fill=fill, width=width, joint="curve")
    r = width // 2
    for x, y in (points[0], points[-1]):
        draw.ellipse((x - r, y - r, x + width - r - 1, y + width - r - 1), fill=fill)


def mask(task: EditTask, size: Size, target: Size) -> Image.Image:
    selected = Image.new("L", target, 0)
    draw = ImageDraw.Draw(selected)
    for mark in task.marks:
        points = _address(mark, size)
        if mark.kind == "box":
            draw.rectangle(points, fill=255)
        else:
            _stroke(draw, points, _diameter(mark, size), 0 if mark.kind == "erase" else 255)
    if target != size:
        if target[0] > size[0]:
            draw.rectangle((size[0], 0, target[0], target[1]), fill=0)
        if target[1] > size[1]:
            draw.rectangle((0, size[1], target[0], target[1]), fill=0)
    edited = selected.histogram()[255]
    if not edited or edited >= size[0] * size[1]:
        selected.close()
        raise PixelError("selection_empty" if not edited else "selection_full")
    return selected


def _guide(task: EditTask, size: Size) -> bytes:
    w, h = size
    r = max(6, round(min(size) * 0.019))
    stroke = max(2, r // 4)
    font = ImageFont.load_default(size=round(r * 1.25))
    with Image.new("RGBA", size) as overlay:
        draw = ImageDraw.Draw(overlay)
        labels = []
        for i, mark in enumerate(task.marks, 1):
            points = _address(mark, size)
            x, y = points[0]
            if mark.kind == "box":
                draw.rectangle(points, outline=RED, width=stroke)
            elif mark.kind == "brush":
                _stroke(draw, points, _diameter(mark, size), (232, 44, 59, 138))
            elif mark.kind == "arrow":
                draw.line(points, width=stroke, fill=RED)
                a, b = points[-1]
                angle = math.atan2(b - y, a - x)
                for d in (-0.53, 0.53):
                    draw.line([(a, b), (round(a - 1.3 * r * math.cos(angle + d)), round(b - 1.3 * r * math.sin(angle + d)))], width=stroke, fill=RED)
            else:
                draw.ellipse((x - stroke, y - stroke, x + stroke, y + stroke), fill=RED, outline=WHITE)
            cx = max(r + 1, min(w - r - 2, x))
            cy = max(r + 1, min(h - r - 2, y - 2 * r if y >= 3 * r else y + 2 * r))
            draw.line([(x, y), (cx, cy)], fill=RED, width=max(1, stroke // 2))
            labels.append((cx, cy, str(i)))
        for cx, cy, label in labels:
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=RED, outline=WHITE, width=max(1, stroke // 2))
            draw.text((cx, cy), label, font=font, anchor="mm", fill=WHITE)
        if overlay.getchannel("A").getextrema()[0] != 0:
            raise PixelError("selection_full")
        return png(overlay)


def _size(size: Size, provider: str, strict: bool) -> Size:
    w, h = size
    minimum = 655360 if provider == "OpenAI" else 921600
    if min(w, h) < 64 or w * h > MAX_SOURCE_PIXELS or max(w, h) > 3 * min(w, h):
        raise PixelError("edit_size")
    scale = max(1, math.sqrt(minimum / (w * h)))
    if strict:
        # Add only multiples-of-16 padding. Never stretch or resample a protected image.
        scale = 1
    elif w * h > 8_000_000 or max(w, h) > 3840:
        scale = min(3840 / max(w, h), math.sqrt(8_000_000 / (w * h)))
    a, b = (math.ceil(n * scale / 16) * 16 for n in size)
    if a * b < minimum or a * b > 8294400 or max(a, b) > 3840 or max(a, b) > 3 * min(a, b):
        raise PixelError("edit_size")
    return (a, b)


@dataclass(frozen=True, slots=True)
class EditInput:
    task: EditTask
    source_digest: str
    target: Size
    endpoint_digest: str


@dataclass(frozen=True, slots=True)
class Parts:
    base: InputImage
    size: Size
    target: Size
    overlay: Part | None
    method: str
    source_digest: str
    selected_pixels: int | None
    feather_px: int

    def params(self) -> dict[str, Part]:
        return {self.method: self.overlay} if self.overlay else {}


def prepare(task: EditTask, provider: str, source: InputImage) -> Parts:
    if len(source.data) >= 50_000_000:
        raise PixelError("edit_size")
    try:
        with Image.open(BytesIO(source.data), formats=("JPEG", "PNG", "WEBP")) as header:
            if header.width * header.height > MAX_SOURCE_PIXELS:
                raise PixelError("edit_size")
    except (OSError, Image.DecompressionBombError):
        raise PixelError("unsupported_format") from None
    method = task.method()
    if provider != "OpenAI" and method != "whole":
        raise PixelError("edit_unsupported")
    overlay = None
    selected_pixels = None
    with decode(source.data, source.mime_type) as raw:
        size = raw.size
        target = _size(size, provider, method == "mask")
        if method == "mask":
            with mask(task, size, target) as area, Image.new("RGBA", target, (255, 255, 255, 255)) as alpha:
                selected_pixels = area.histogram()[255]
                alpha.putalpha(ImageOps.invert(area))
                overlay = ("mask.png", png(alpha), "image/png")
                if len(overlay[1]) >= 4_000_000:
                    raise PixelError("edit_size")
            with Image.new("RGBA", target, (255, 255, 255, 255)) as padded:
                padded.paste(raw, (0, 0))
                data = png(padded)
        else:
            if method == "markup":
                overlay = ("markup.png", _guide(task, size), "image/png")
            data = png(raw)
        if len(data) >= (50_000_000 if provider == "OpenAI" else 30 * 1024 * 1024) or (overlay and len(overlay[1]) >= 50_000_000):
            raise PixelError("edit_size")
        return Parts(InputImage(data, "image/png", "source.png"), size, target, overlay, method, hashlib.sha256(source.data).hexdigest(), selected_pixels, task.feather_px)


def _inner_fade(area: Image.Image, radius: int) -> Image.Image:
    """Smoothstep inside a binary selection. Reduce the fade for thin strokes.

    No dilation of the provider mask. The local maximum only normalizes the
    ramp so an isolated dot and the centre of a narrow line stay opaque.
    """
    import cv2
    import numpy as np

    distance = np.asarray(cv2.distanceTransform(np.asarray(area), cv2.DIST_L2, 5), dtype=np.float32)
    np.minimum(distance, float(radius), out=distance)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * radius + 1,) * 2)
    extent = np.asarray(cv2.dilate(distance, kernel), dtype=np.float32)
    # Include the first interior pixel in the seam for multi-pixel ramps.
    # For single-pixel components keep the full edit instead.
    gradient = extent >= 2
    np.subtract(distance, 1, out=distance, where=gradient)
    np.maximum(distance, 0, out=distance)
    np.subtract(extent, 1, out=extent, where=gradient)
    np.maximum(extent, 1, out=extent)
    distance /= extent
    extent[:] = 3 - 2 * distance
    distance *= distance
    distance *= extent
    distance *= 255
    return Image.fromarray(np.rint(distance, out=distance).astype(np.uint8))


def _composite(base: Image.Image, changed: Image.Image, area: Image.Image, radius: int) -> None:
    # A mask response can contain just a foreground cutout and a translucent
    # shadow. On an opaque source this is a patch, not a request to punch a
    # hole in the background. Apply the coverage exactly once, before feathering.
    with _inner_fade(area, radius) if radius else nullcontext(area) as fade:
        opaque = base.getchannel("A").getextrema() == (255, 255)
        if opaque and changed.getchannel("A").getextrema() != (255, 255):
            with Image.alpha_composite(base, changed) as patch:
                base.paste(patch, (0, 0), fade)
            return
        if not radius or opaque:
            base.paste(changed, (0, 0), fade)
            return
        # Premultiply only for the transition. At both ends preserve even
        # hidden RGB in fully transparent texels, without rounding it twice.
        with base.convert("RGBa") as under, changed.convert("RGBa") as over:
            under.paste(over, (0, 0), fade)
            with under.convert("RGBA") as blended:
                base.paste(blended, (0, 0), fade.point([0] + [255] * 254 + [0]))
        base.paste(changed, (0, 0), fade.point([0] * 255 + [255]))


def finish(parts: Parts, result: ImageResult) -> ImageResult:
    if len(result.images) != 1:
        raise PixelError("candidate_unavailable")
    output = result.images[0]
    with decode(output.data, output.mime_type) as changed:
        if parts.method != "mask":
            return ImageResult([GeneratedImage(png(changed), "image/png")], result.usage)
        if not parts.overlay or changed.size != parts.target:
            raise PixelError("selection_mismatch")
        with decode(parts.base.data, "image/png", parts.target) as base, Image.open(BytesIO(parts.overlay[1])) as alpha:
            # Padding at the right and bottom must never introduce an artificial
            # border where a selection intentionally reaches the canvas edge.
            bounds = (0, 0, *parts.size)
            with base.crop(bounds) as cropped, changed.crop(bounds) as pixels, ImageOps.invert(alpha.getchannel("A").crop(bounds)) as area:
                _composite(cropped, pixels, area, parts.feather_px)
                return ImageResult([GeneratedImage(png(cropped), "image/png")], result.usage)


def proof(parts: Parts) -> str:
    """Low-resolution review of the actual layer that will accompany the full source."""
    from base64 import b64encode

    with decode(parts.base.data, "image/png") as raw:
        if parts.overlay:
            with Image.open(BytesIO(parts.overlay[1])) as overlay:
                if parts.method == "mask":
                    with Image.new("RGBA", raw.size, RED) as tint:
                        tint.putalpha(ImageOps.invert(overlay.getchannel("A")).point([0] * 128 + [125] * 128))
                        raw.alpha_composite(tint)
                else:
                    raw.alpha_composite(overlay)
        raw.thumbnail((320, 320), Image.Resampling.LANCZOS)
        return b64encode(png(raw)).decode("ascii")
