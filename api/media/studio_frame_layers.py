"""Author-approved WebGL plates are untrusted uploads, never proof of a Blender job."""

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Literal

from PIL import Image

from api.media.studio_protocol import FPS, SIZES, Format, StudioError

KIT = "stage-frame/1"
NAMES = {
    "set": ("布景", "Set"),
    "figure": ("角色", "Figure"),
    "hair": ("发束", "Hair"),
    "plate": ("护甲", "Armour"),
    "banner": ("披带", "Ribbons"),
    "prop": ("道具", "Prop"),
}
LIMIT = 5 * 1024 * 1024
Language = Literal["zh", "en"]
Json = dict[str, Any]


def _crop(path: Path, stream: BinaryIO, size: tuple[int, int], full: bool) -> Json:
    # All Studio gates are divisible into 40 cells per axis. Snap *outwards*
    # so the 1/1000 board transform preserves exact native pixel coordinates.
    w, h = size
    dx, dy = w // 40, h // 40
    stream.seek(0)
    try:
        with Image.open(stream, formats=("PNG",)) as source:
            if source.size != size or source.mode != "RGBA" or getattr(source, "is_animated", False):
                raise StudioError("invalid_media")
            bounds = source.getbbox(alpha_only=True)
            if bounds is None:
                raise StudioError("invalid_media")
            x, y, right, bottom = bounds
            if full:
                x, y, right, bottom = 0, 0, w, h
            x, y = x // dx, y // dy
            right, bottom = (right + dx - 1) // dx, (bottom + dy - 1) // dy
            with source.crop((x * dx, y * dy, right * dx, bottom * dy)) as plate:
                plate.info.clear()
                plate.save(path, format="PNG")
    except (Image.DecompressionBombError, OSError, ValueError, OverflowError, SyntaxError, EOFError):
        raise StudioError("invalid_media") from None
    return {"x": 25 * x, "y": 25 * y, "width": 25 * (right - x), "height": 25 * (bottom - y)}


@dataclass(frozen=True, slots=True)
class FrameLayers:
    format: Format
    frame: int
    language: Language
    planes: dict[str, BinaryIO]

    def identity(self) -> list[Any]:
        hashes = []
        for part, stream in self.planes.items():
            stream.seek(0)
            result = hashlib.sha256()
            while block := stream.read(1 << 17):
                result.update(block)
            hashes.append((part, result.hexdigest()))
        return [KIT, self.format, self.frame, self.language, hashes]

    def sources(self, folder: Path) -> Iterator[tuple[str, str, Path, Json]]:
        seconds, fr = divmod(self.frame, FPS)
        code = f"{seconds // 60:02}:{seconds % 60:02}:{fr:02}"
        for part, stream in self.planes.items():
            dest = folder / part
            rect = _crop(dest, stream, SIZES[self.format], part == "set")
            title = NAMES[part][0 if self.language == "zh" else 1] + " · " + code
            origin = {"kind": "upload", "piece": part, "kit": KIT, "plate": {**rect, "format": self.format, "frame": self.frame}}
            yield part, title, dest, origin
