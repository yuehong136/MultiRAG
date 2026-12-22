"""Flat OpenRaster 0.0.6 interchange for a saved private board.

Only rasterised board pixels and display names cross this boundary. No source
files, editor history, storage keys or paths from the document enter the zip.
"""

from collections.abc import Mapping
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from PIL import Image

from api.media.studio_board import composite, single_plane
from api.media.studio_protocol import SIZES, Board, Layer, StudioError

MIME = "image/openraster"
VERSION = "openraster/1"
# 48 full-size RGBA plates, the base and merged copy fit even for noisy inputs.
_LIMIT = 256 * 1024**2


def selected(board: Board, hidden: bool) -> list[Layer]:
    return [layer for layer in board.layers if hidden or (layer.visible and layer.opacity)]


def _png(bundle: ZipFile, target: str, image: Image.Image) -> None:
    with BytesIO() as data:
        image.save(data, format="PNG", compress_level=4)
        bundle.writestr(ZipInfo(target), data.getvalue())


def _name(layer: Layer, labels: Mapping[str, str], index: int) -> str:
    # Never use text contents as names. Escape XML via ElementTree after
    # filtering controls, private directional formatting and noncharacters.
    fallback = f"{layer.kind.title()} {index}"
    name = labels.get(layer.asset_id or "", fallback)
    return "".join(c for c in name if c.isprintable()).strip()[:160] or fallback


def write(out: BinaryIO, board: Board, assets: dict[str, Path], labels: Mapping[str, str], *, hidden: bool) -> None:
    parts = selected(board, hidden)
    if not parts:
        raise StudioError("invalid_document")
    w, h = SIZES[board.format]
    image = ET.Element("image", version="0.0.6", w=str(w), h=str(h))
    stack = ET.SubElement(image, "stack")
    with ZipFile(out, "w", compression=ZIP_STORED, allowZip64=False) as bundle:
        bundle.writestr(ZipInfo("mimetype"), MIME)
        # Studio stores back to front. ORA places the topmost layer first.
        for index, layer in reversed(list(enumerate(parts, 1))):
            target = f"data/layer{index:02d}.png"
            with single_plane(board, layer, assets) as plane:
                rect = plane.getbbox(alpha_only=True) or (0, 0, 1, 1)
                with plane.crop(rect) as tile:
                    _png(bundle, target, tile)
            ET.SubElement(
                stack,
                "layer",
                {
                    "name": _name(layer, labels, index),
                    "src": target,
                    "x": str(rect[0]),
                    "y": str(rect[1]),
                    "opacity": str(layer.opacity / 100),
                    "visibility": "visible" if layer.visible else "hidden",
                    "edit-locked": "true" if layer.locked else "false",
                    "composite-op": "svg:src-over",
                },
            )
        # Opaque board colour is editable separately from any scenery plate.
        with Image.new("RGBA", (w, h), board.color) as base:
            _png(bundle, "data/base.png", base)
        ET.SubElement(stack, "layer", name="Background", src="data/base.png", x="0", y="0")
        bundle.writestr(ZipInfo("stack.xml"), ET.tostring(image, encoding="UTF-8", xml_declaration=True))
        with composite(board, assets) as merged:
            _png(bundle, "mergedimage.png", merged)
            merged.thumbnail((256, 256), Image.Resampling.LANCZOS)
            _png(bundle, "Thumbnails/thumbnail.png", merged)
    if out.tell() > _LIMIT:
        raise StudioError("media_too_large", 413)
