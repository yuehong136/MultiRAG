"""Selection, orientation and cross-user boundary for generated images."""

import asyncio
from io import BytesIO

import pytest
from PIL import Image

from api.db.services import image_assets
from api.db.services.file_service import RuntimeAttachmentError
from core.llm.image_generation import InputImage


def _png(size: tuple[int, int] = (2, 2), mode: str = "RGBA", alpha: int = 0) -> InputImage:
    image = Image.new(mode, size, "white")
    if mode == "RGBA":
        image.putpixel((0, 0), (0, 0, 0, alpha))
    buf = BytesIO()
    image.save(buf, "PNG")
    return InputImage(buf.getvalue(), "image/png", "selection.png")


@pytest.mark.parametrize("encoding", ["alpha", "grayscale", "binary"])
def test_selection_follows_display_orientation_and_provider_polarity(encoding: str) -> None:
    image = Image.new("RGB", (2, 3), "white")
    orientation = Image.Exif()
    orientation[274] = 6
    buf = BytesIO()
    image.save(buf, "JPEG", exif=orientation)
    base = InputImage(buf.getvalue(), "image/jpeg", "rotated.jpg")
    source, (name, data, mime) = image_assets._checked_mask(base, _png((3, 2)), encoding)
    assert (name, mime) == ("mask.png", "image/png")
    with Image.open(BytesIO(source.data)) as normalized, Image.open(BytesIO(data)) as mask:
        assert normalized.size == mask.size == (3, 2)
        assert normalized.format == mask.format == "PNG"
        assert 274 not in normalized.getexif()
        assert mask.getpixel((0, 0)) == ((0, 0, 0, 0) if encoding == "alpha" else 255)
        assert mask.getpixel((1, 0)) == ((255, 255, 255, 255) if encoding == "alpha" else 0)


@pytest.mark.parametrize(
    "mask",
    [_png(alpha=255), _png((3, 3)), _png(mode="RGB"), InputImage(b"invalid", "image/png", "mask.png"), InputImage(b"0" * 4_000_000, "image/png", "mask.png")],
    ids=["empty", "shape", "no-alpha", "invalid", "oversize"],
)
def test_bad_masks_never_reach_the_provider(mask: InputImage) -> None:
    with pytest.raises(RuntimeAttachmentError):
        image_assets._checked_mask(_png(), mask, "alpha")


def test_selection_checks_owner_and_does_not_change_references_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str]]] = []

    async def resolve(owner_id: str, file_ids: list[str]) -> list[dict[str, str]]:
        calls.append((owner_id, file_ids))
        raise RuntimeAttachmentError("private storage detail")

    monkeypatch.setattr(image_assets.FileService, "resolve_runtime_uploads", resolve)
    refs = [_png()]
    for encoding, message in [(None, "supported model"), ("alpha", "does not exist")]:
        with pytest.raises(RuntimeAttachmentError, match=message):
            asyncio.run(image_assets.selection("owner", refs, "d" * 32, encoding))
    assert calls == [("owner", ["d" * 32])]
    assert refs == [_png()]
