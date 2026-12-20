"""Keep baked-in shadows aligned with a cutout when changing the aspect ratio."""

from PIL import Image, ImageFilter

from api.media.artwork_pixels import PixelError
from api.media.artwork_protocol import Layer


def _bounds(item: Layer) -> tuple[float, float, float, float]:
    left, top, right, bottom = item.bounds
    t = item.transform
    return (left + right) / 2 + t.dx, (top + bottom) / 2 + t.dy, (right - left) * t.scale_x, (bottom - top) * t.scale_y


def _extend(canvas: Image.Image, box: tuple[int, int, int, int]) -> None:
    """Fill only the uncovered margins from adjacent pixels. Never tile the subject."""
    x, y, right, bottom = box
    w, h = canvas.size
    if box == (0, 0, w, h):
        return
    # Extend sides first so the top and bottom strips already include corners.
    for src, dest in (
        ((x, y, x + 1, bottom), (0, y, x, bottom)),
        ((right - 1, y, right, bottom), (right, y, w, bottom)),
        ((0, y, w, y + 1), (0, 0, w, y)),
        ((0, bottom - 1, w, bottom), (0, bottom, w, h)),
    ):
        width, height = dest[2] - dest[0], dest[3] - dest[1]
        if width and height:
            with canvas.crop(src) as edge, edge.resize((width, height), Image.Resampling.NEAREST) as fill:
                canvas.paste(fill, dest)
    # Feather outward only. The original rectangle must stay pixel-exact,
    # including details directly underneath an antialiased foreground.
    radius = max(1, min(w, h) / 32)
    with Image.new("L", canvas.size, 255) as mask:
        mask.paste(0, box)
        with mask.filter(ImageFilter.GaussianBlur(radius)) as soft, soft.point([max(0, i * 2 - 255) for i in range(256)]) as mix:
            mix.paste(0, box)
            with canvas.filter(ImageFilter.GaussianBlur(radius)) as blurred:
                canvas.paste(blurred, mask=mix)


def follow_subject(source: Image.Image, size: tuple[int, int], original: list[Layer], placed: list[Layer]) -> Image.Image | None:
    """Map a source scene to the same scale and center shift as its largest visible raster."""
    candidates = [i for i, layer in enumerate(original) if layer.mode == "raster" and layer.visible and layer.opacity]
    if not candidates:
        return None
    index = max(candidates, key=lambda i: _area(original[i]))
    sx, sy, width, _ = _bounds(original[index])
    tx, ty, target_width, _ = _bounds(placed[index])
    scale = target_width / width
    dx, dy = tx - sx * scale, ty - sy * scale
    # Inverse sampling limits the allocation to a single board even if the
    # selected product covers only a small part of a large source image.
    x, y = max(0, round(dx)), max(0, round(dy))
    right = min(size[0], round(dx + source.width * scale))
    bottom = min(size[1], round(dy + source.height * scale))
    if right <= x or bottom <= y:
        raise PixelError("layer_outside")
    affine = (1 / scale, 0, (x - dx) / scale, 0, 1 / scale, (y - dy) / scale)
    result = Image.new("RGBA", size)
    try:
        with source.transform((right - x, bottom - y), Image.Transform.AFFINE, affine, resample=Image.Resampling.BICUBIC) as tile:
            result.paste(tile, (x, y))
        _extend(result, (x, y, right, bottom))
        return result
    except BaseException:
        result.close()
        raise


def _area(item: Layer) -> float:
    _, _, width, height = _bounds(item)
    return width * height
