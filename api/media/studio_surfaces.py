"""Turn a project picture into the flat sheet of one part. The page crops with the same whole-pixel rule."""

from io import BytesIO
from pathlib import Path

from PIL import Image

from api.media.studio_codec import photo


def crop(width: int, height: int, sheet: tuple[int, int]) -> tuple[int, int, int, int]:
    """The largest centred box with the sheet's shape. Never stretch a picture to fit."""
    across, down = sheet
    if width * down > height * across:
        w, h = max(1, (2 * height * across + down) // (2 * down)), height
    else:
        w, h = width, max(1, (2 * width * down + across) // (2 * across))
    x, y = (width - w) // 2, (height - h) // 2
    return x, y, x + w, y + h


def cloth(path: Path, sheet: tuple[int, int]) -> bytes:
    """Clear areas become white. Fabric in a shot is always opaque."""
    with photo(path) as image:
        flat = Image.new("RGBA", image.size, "white")
        flat.alpha_composite(image)
    out = BytesIO()
    flat.convert("RGB").crop(crop(*flat.size, sheet)).save(out, format="PNG")
    return out.getvalue()
