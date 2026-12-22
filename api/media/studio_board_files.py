"""Raster PSD and OpenRaster 0.0.6 interchange for a saved private board.

Only rasterised board pixels and display names cross this boundary. No source
files, editor history, storage keys or paths from the document enter the zip.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, Literal
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from PIL import Image

from api.media.studio_board import composite, single_plane
from api.media.studio_protocol import SIZES, Board, Layer, StudioError

Kind = Literal["psd", "ora"]
MIME: dict[Kind, str] = {"psd": "image/vnd.adobe.photoshop", "ora": "image/openraster"}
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


@contextmanager
def _clip(board: Board, layer: Layer, paths: dict[str, Path]) -> Iterator[tuple[int, int, Image.Image]]:
    with single_plane(board, layer, paths) as plane:
        rect = plane.getbbox(alpha_only=True) or (0, 0, 1, 1)
        with plane.crop(rect) as tile:
            yield rect[0], rect[1], tile


def _ora(out: BinaryIO, board: Board, assets: dict[str, Path], labels: Mapping[str, str], parts: list[Layer]) -> None:
    w, h = SIZES[board.format]
    image = ET.Element("image", version="0.0.6", w=str(w), h=str(h))
    stack = ET.SubElement(image, "stack")
    with ZipFile(out, "w", compression=ZIP_STORED, allowZip64=False) as bundle:
        bundle.writestr(ZipInfo("mimetype"), MIME["ora"])
        # Studio stores back to front. ORA places the topmost layer first.
        for index, layer in reversed(list(enumerate(parts, 1))):
            target = f"data/layer{index:02d}.png"
            with _clip(board, layer, assets) as (left, top, tile):
                _png(bundle, target, tile)
            ET.SubElement(
                stack,
                "layer",
                {
                    "name": _name(layer, labels, index),
                    "src": target,
                    "x": str(left),
                    "y": str(top),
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


def _psd(out: BinaryIO, board: Board, assets: dict[str, Path], labels: Mapping[str, str], parts: list[Layer]) -> None:
    from psd_tools import PSDImage
    from psd_tools.constants import Compression, ProtectedFlags, Tag
    from psd_tools.psd import PSD
    from psd_tools.psd.header import FileHeader
    from psd_tools.psd.image_data import ImageData
    from psd_tools.psd.image_resources import ImageResources

    w, h = SIZES[board.format]
    # PixelLayer.frompil keeps alpha as native layer transparency in RGBA
    # documents. RGB targets would create a separate user mask for each part.
    record = PSD(header=FileHeader(width=w, height=h, channels=4), image_resources=ImageResources.new(), image_data=ImageData(compression=Compression.RLE))
    doc = PSDImage(record)
    with Image.new("RGBA", (w, h), board.color) as base:
        doc.create_pixel_layer(base, name="Background")
    for index, layer in enumerate(parts, 1):
        with _clip(board, layer, assets) as (left, top, tile):
            plane = doc.create_pixel_layer(tile, name=f"Layer {index}", top=top, left=left, opacity=round(layer.opacity * 255 / 100))
        # Assign via the Unicode layer-name setter, including non-MacRoman titles.
        plane.name = _name(layer, labels, index)
        plane.visible = layer.visible
        if layer.locked:
            # psd-tools 1.28.0 lock() mutates a temporary setting on first use.
            # Store the flag itself, which survives a write and reopen.
            plane.tagged_blocks.set_data(Tag.PROTECTED_SETTING, int(ProtectedFlags.COMPLETE))
    # The board has an opaque base. Use its canonical RGB preview directly,
    # leaving the layer transparency channels intact. No optional compositor.
    with composite(board, assets) as merged:
        record.header.channels = 3
        record.image_data.set_data([merged.getchannel(i).tobytes() for i in range(3)], record.header)
    record.write(out)


def write(out: BinaryIO, board: Board, assets: dict[str, Path], labels: Mapping[str, str], *, kind: Kind, hidden: bool) -> None:
    parts = selected(board, hidden)
    if not parts:
        raise StudioError("invalid_document")
    build = _psd if kind == "psd" else _ora
    build(out, board, assets, labels, parts)
    if out.tell() > _LIMIT:
        raise StudioError("media_too_large", 413)
