"""Annotation alignment, endpoint separation and pixel guarantees."""

from io import BytesIO
from itertools import pairwise
from typing import Any

import pytest
from PIL import Image, ImageChops
from pydantic import ValidationError

from api.media.artwork_pixels import PixelError, png
from api.media.edit_pixels import finish, instructions, overlap, prepare, proof
from api.media.edit_protocol import EditState, EditTask, Mark
from common.image_providers import GeneratedImage, ImageResult, InputImage


def _task(*marks: dict[str, Any], mode: str = "guide", prompt: str = "") -> EditTask:
    return EditTask.model_validate({"id": "1" * 32, "version_id": "2" * 32, "marks": list(marks), "mode": mode, "prompt": prompt})


def _source(w: int = 1080, h: int = 1080) -> InputImage:
    with Image.new("RGBA", (w, h), (15, 29, 81, 185)) as canvas:
        return InputImage(png(canvas), "image/png", "secret.png")


def _pixel(image: Image.Image, x: int, y: int) -> tuple[int, ...]:
    value = image.getpixel((x, y))
    assert isinstance(value, tuple) and len(value) == 4
    return value


def _result(size: tuple[int, int]) -> ImageResult:
    with Image.new("RGB", size, "red") as canvas:
        return ImageResult([GeneratedImage(png(canvas), "image/png")], {"total_tokens": 42})


PIN = {"kind": "pin", "points": [{"x": 2500, "y": 2000}], "note": "blue"}
BOX = {"kind": "box", "points": [{"x": 2500, "y": 2500}, {"x": 7500, "y": 7500}], "note": "white"}
ARROW = {"kind": "arrow", "points": [{"x": 200, "y": 300}, {"x": 500, "y": 700}], "note": "green"}
BRUSH: dict[str, Any] = {"kind": "brush", "points": [{"x": 5000, "y": 5000}, {"x": 7000, "y": 7000}], "width": 600, "note": "blue"}


def test_group_notes_as_one_distinct_transparent_part_and_strip_metadata() -> None:
    task = _task(PIN, ARROW, BOX, BRUSH)
    original = _source()
    edit = prepare(task, "OpenAI", original)
    assert edit.base.name == "source.png" and set(edit.params()) == {"markup"}
    with Image.open(BytesIO(edit.params()["markup"][1])) as image:
        assert image.size == (1080, 1080) and image.getchannel("A").getextrema() == (0, 255)
        assert _pixel(image, 270, 216)[3] == 255 and _pixel(image, 1050, 1000)[3] == 0
    assert proof(edit).startswith("iVBOR")
    text = instructions(task)
    assert "1. pin" in text and "2. arrow" in text and "4. brush" in text and "blue" in text
    assert overlap(task) and not overlap(_task(ARROW, PIN))
    with pytest.raises(PixelError, match="edit_unsupported"):
        prepare(task, "VolcEngine", original)
    assert prepare(_task(prompt="blue"), "VolcEngine", original).params() == {}


def test_protect_all_rgba_outside_half_open_box_and_erased_stroke_with_padding() -> None:
    task = _task(BOX, {**BRUSH, "kind": "erase", "note": ""}, mode="strict")
    parts = prepare(task, "OpenAI", _source(1080, 1920))
    assert parts.target == (1088, 1920) and set(parts.params()) == {"mask"}
    with Image.open(BytesIO(parts.params()["mask"][1])) as alpha:
        assert _pixel(alpha, 270, 480)[3] == 0
        assert _pixel(alpha, 810, 1450)[3] == 255 and _pixel(alpha, 540, 960)[3] == 255
        assert _pixel(alpha, 1084, 800)[3] == 255
    result = finish(parts, _result(parts.target))
    assert result.total_tokens == 42
    with Image.open(BytesIO(result.images[0].data)) as image:
        assert image.size == (1080, 1920)
        assert image.getpixel((270, 480)) == (255, 0, 0, 255)
        assert image.getpixel((269, 480)) == image.getpixel((810, 480)) == image.getpixel((540, 960)) == (15, 29, 81, 185)
        with Image.open(BytesIO(parts.base.data)) as base, Image.open(BytesIO(parts.params()["mask"][1])) as alpha:
            diff = ImageChops.difference(image, base.crop((0, 0, 1080, 1920)))
            diff.paste((0, 0, 0, 0), (0, 0, 1080, 1920), alpha.crop((0, 0, 1080, 1920)).getchannel("A").point([255] + [0] * 255))
            assert all(channel.getbbox() is None for channel in diff.split())
    with pytest.raises(PixelError, match="selection_mismatch"):
        finish(parts, _result((900, 1200)))
    with pytest.raises(PixelError, match="candidate_unavailable"):
        finish(parts, ImageResult([]))


@pytest.mark.parametrize("orientation", range(1, 9))
def test_display_orientation(orientation: int) -> None:
    data = BytesIO()
    with Image.new("RGB", (960, 768), "orange") as raw:
        meta = Image.Exif()
        meta[274] = orientation
        raw.save(data, "JPEG", exif=meta)
    parts = prepare(_task(PIN), "OpenAI", InputImage(data.getvalue(), "image/jpeg"))
    size = (768, 960) if orientation >= 5 else (960, 768)
    with Image.open(BytesIO(parts.base.data)) as base, Image.open(BytesIO(parts.params()["markup"][1])) as overlay:
        assert base.size == overlay.size == size and not base.getexif()
        assert _pixel(overlay, size[0] // 4, size[1] // 5)[3] == 255


@pytest.mark.parametrize(
    "mark",
    [
        {"kind": "pin", "points": []},
        {**BOX, "points": list(reversed(BOX["points"]))},
        {**PIN, "points": [{"x": -1, "y": 3}]},
        {**PIN, "points": [{"x": 1.5, "y": 3}]},
        {**BRUSH, "width": 0},
        {**ARROW, "note": "bad\x00value"},
        {**PIN, "url": "untrusted"},
        {**BRUSH, "points": BRUSH["points"] * 129},
    ],
)
def test_invalid_annotations(mark: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Mark.model_validate(mark)


def test_empty_duplicate_and_overflow() -> None:
    with pytest.raises(PixelError, match="selection_empty"):
        prepare(_task(BRUSH, {**BRUSH, "kind": "erase", "note": ""}, mode="strict"), "OpenAI", _source())
    with pytest.raises(PixelError, match="selection_full"):
        prepare(_task({**BOX, "points": [{"x": 0, "y": 0}, {"x": 10000, "y": 10000}]}, mode="strict"), "OpenAI", _source())
    with pytest.raises(ValidationError):
        _task(PIN, mode="strict")
    with pytest.raises(PixelError, match="note_required"):
        instructions(_task({**PIN, "note": " "}))
    with pytest.raises(ValidationError):
        EditState(tasks=[_task(PIN)] * 2)
    with pytest.raises(ValidationError):
        _task(*[PIN] * 13)
    with pytest.raises(PixelError, match="edit_size"):
        prepare(_task(BOX, mode="strict"), "OpenAI", _source(256, 300))


def test_inward_feather_uses_binary_provider_mask_and_preserves_rgba_edges() -> None:
    hard = _task(BOX, {**BRUSH, "kind": "erase", "note": ""}, mode="strict")
    base = _source()
    soft = hard.model_copy(update={"feather_px": 24})
    parts = prepare(soft, "OpenAI", base)
    assert parts.params() == prepare(hard, "OpenAI", base).params()
    assert parts.selected_pixels and parts.selected_pixels < 540 * 540
    result = finish(parts, _result(parts.target))
    with Image.open(BytesIO(result.images[0].data)) as edited:
        ramp = [_pixel(edited, x, 320) for x in range(269, 295)]
        assert ramp[0] == ramp[1] == (15, 29, 81, 185)
        assert ramp[-1] == (255, 0, 0, 255)
        assert all(a[3] <= b[3] for a, b in pairwise(ramp))
        assert 15 < ramp[12][0] < 255 and 185 < ramp[12][3] < 255
        assert edited.getpixel((540, 540)) == (15, 29, 81, 185)
        with Image.open(BytesIO(base.data)) as source, Image.open(BytesIO(parts.params()["mask"][1])) as mask:
            diff = ImageChops.difference(edited, source)
            assert all(not ImageChops.multiply(channel, mask.getchannel("A").crop(source.getbbox())).getbbox() for channel in diff.split())


def test_feather_preserves_narrow_ink_and_does_not_bleed_padding_into_output() -> None:
    dot = {"kind": "brush", "points": [{"x": 1000, "y": 1000}], "width": 30}
    edge = {"kind": "box", "points": [{"x": 5000, "y": 5000}, {"x": 10000, "y": 10000}]}
    task = _task(dot, edge, mode="strict").model_copy(update={"feather_px": 64})
    parts = prepare(task, "OpenAI", _source())
    with Image.open(BytesIO(finish(parts, _result(parts.target)).images[0].data)) as edited:
        assert edited.getpixel((108, 108)) == edited.getpixel((1079, 1079)) == (255, 0, 0, 255)
        assert edited.getpixel((115, 108)) == (15, 29, 81, 185)


@pytest.mark.parametrize(("mode", "radius"), [("guide", 1), ("strict", -1), ("strict", 65), ("strict", True)])
def test_reject_non_mask_or_out_of_range_feather(mode: str, radius: Any) -> None:
    with pytest.raises(ValidationError):
        EditTask.model_validate({**_task(BOX, mode=mode).model_dump(), "feather_px": radius})


@pytest.mark.parametrize("radius", [0, 24])
def test_opaque_photo_keeps_its_background_under_a_transparent_provider_cutout(radius: int) -> None:
    task = _task(BOX, mode="strict").model_copy(update={"feather_px": radius})
    mint = (156, 221, 200, 255)
    with Image.new("RGBA", (1080, 1080), mint) as photo:
        parts = prepare(task, "OpenAI", InputImage(png(photo), "image/png"))
    with Image.new("RGBA", parts.target, (255, 255, 255, 0)) as patch:
        patch.putpixel((400, 600), (255, 120, 15, 255))
        patch.putpixel((400, 601), (0, 0, 0, 128))
        patch.putpixel((269, 600), (11, 43, 81, 255))
        patch.putpixel((282, 600), (0, 0, 0, 128))
        result = finish(parts, ImageResult([GeneratedImage(png(patch), "image/png")]))
    with Image.open(BytesIO(result.images[0].data)) as out:
        assert out.size == (1080, 1080) and out.getchannel("A").getextrema() == (255, 255)
        assert out.getpixel((399, 600)) == out.getpixel((269, 600)) == mint
        assert out.getpixel((400, 600)) == (255, 120, 15, 255)
        assert out.getpixel((400, 601)) == (78, 110, 100, 255)
        edge = _pixel(out, 282, 600)
        if radius:
            assert 78 < edge[0] < 156
        else:
            assert edge == (78, 110, 100, 255)


def test_transparent_original_retains_editable_alpha_and_hidden_rgb() -> None:
    task = _task(BOX, mode="strict").model_copy(update={"feather_px": 24})
    parts = prepare(task, "OpenAI", _source())
    with Image.new("RGBA", parts.target, (11, 43, 81, 0)) as patch:
        result = finish(parts, ImageResult([GeneratedImage(png(patch), "image/png")]))
    with Image.open(BytesIO(result.images[0].data)) as out:
        assert out.getpixel((269, 600)) == (15, 29, 81, 185)
        assert out.getpixel((400, 600)) == (11, 43, 81, 0)
        assert 0 < _pixel(out, 282, 600)[3] < 185
