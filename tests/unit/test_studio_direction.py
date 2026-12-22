"""Private scope, matte, keyframe and timing invariants shared by every adapter."""

from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from pydantic import ValidationError

from api.media import studio_footage as footage
from api.media.edit_pixels import finish
from api.media.studio_codec import ffmpeg, probe
from api.media.studio_direction import Direction, Target, bind, variant_board
from api.media.studio_protocol import Board, Clip, Cut, Layer, Shot, StudioError, Take
from common.image_providers import GeneratedImage, ImageResult

REV, CLIP, TAKE, SHOT, ASSET, MODEL, TEXT, REFERENCE = [str(i) * 32 for i in range(1, 9)]
BOX = {"kind": "box", "points": [{"x": 2000, "y": 2000}, {"x": 8000, "y": 8000}], "note": "private pin"}
KEYS = [{"at": 0, "x": 500, "y": 500, "zoom": 100}, {"at": 8, "x": 700, "y": 300, "zoom": 115}, {"at": 23, "x": 850, "y": 150, "zoom": 135}]


def spec(**change: Any) -> Direction:
    return Direction.model_validate({"revision_id": REV, "target_id": CLIP, "end": 24, "variants": [{"prompt": "private instruction"}], "model_id": MODEL, "action": "edit"} | change)


def cut() -> Cut:
    return Cut(clips=[Clip(id=CLIP, shot_id=SHOT, take_id=TAKE, frames=96, in_frame=28)], shots=[Shot(id=SHOT, title="Unchanged", takes=[Take(id=TAKE, asset_id=ASSET)])])


@pytest.mark.parametrize(
    "change",
    [
        {"start": 5},
        {"frame": 24},
        {"end": 289},
        {"end": 0},
        {"model_id": None},
        {"mode": "mask"},
        {"marks": [BOX]},
        {"mode": "mask", "marks": [{"kind": "pin", "points": [{"x": 5, "y": 5}]}]},
        {"reference_ids": [REFERENCE, REFERENCE]},
        {"reference_ids": ["http://localhost"]},
        {"first_id": ASSET},
        {"action": "motion", "reference_ids": [REFERENCE], "use_last": True},
        {"action": "motion", "first_id": REFERENCE, "reference_ids": [REFERENCE]},
        {"action": "motion", "last_id": REFERENCE, "use_last": True},
        {"action": "motion", "variants": [{"prompt": "x"}] * 2},
        {"action": "camera", "variants": [{}], "model_id": None, "keys": KEYS[:2]},
        {"action": "frame", "variants": [{}], "model_id": None},
        {"action": "layout", "variants": [{}], "model_id": None},
        {"action": "edit", "variants": [{"prompt": "x"}] * 5},
        {"action": "edit", "variants": [{"prompt": "x", "picture_id": ASSET}]},
        {"action": "ideas", "variants": [{"prompt": "x", "caption": "x"}]},
    ],
)
def test_reject_incoherent_direction(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        spec(**change)


def test_saved_placement_and_layer_scope() -> None:
    doc = cut()
    req = spec(mode="mask", marks=[BOX], reference_ids=[REFERENCE])
    assert "private" not in str(req.persist())
    target, inputs = bind(doc, req)
    assert (target.offset, inputs) == (28, {REFERENCE, ASSET})
    doc.clips[0].locked = True
    with pytest.raises(StudioError, match="placement_locked"):
        bind(doc, req)
    doc.board = Board(layers=[Layer(id=TEXT, kind="text", text="before", font="test"), Layer(id=REFERENCE, kind="image", asset_id=ASSET)])
    layout = spec(target_id=REFERENCE, action="layout", model_id=None, end=1, text_id=TEXT, variants=[{"caption": "after", "picture_id": REV}])
    assert bind(doc, layout)[1] == {ASSET, REV}
    changed = variant_board(doc.board, layout, 0)
    assert changed.layers[0].text == "after" and changed.layers[1].asset_id == REV
    assert doc.board.layers[0].text == "before" and doc.board.layers[1].asset_id == ASSET
    doc.board.layers[0].locked = True
    with pytest.raises(StudioError, match="placement_locked"):
        bind(doc, layout)


def test_pixels_and_video_roles(tmp_path: Path) -> None:
    file = tmp_path / "in.png"
    Image.new("RGB", (1280, 720), "red").save(file)
    source = footage.Footage(bind(cut(), spec())[0], file, False)
    parts = footage.image_parts(source, spec(marks=[BOX], mode="mask", feather=8), "OpenAI")
    change = tmp_path / "blue.png"
    Image.new("RGB", (1280, 720), "blue").save(change)
    out = finish(parts, ImageResult([GeneratedImage(change.read_bytes(), "image/png")]))
    with Image.open(BytesIO(out.images[0].data)) as edited:
        assert edited.getpixel((5, 10)) == (255, 0, 0, 255)
        assert edited.getpixel((500, 510)) == (0, 0, 255, 255)
    single = footage.video_spec(source, spec(action="motion", last_id=REFERENCE), {REFERENCE: change})
    assert single.first_frame and single.last_frame and not single.references and single.seconds == 4 and not single.generate_audio
    multi = footage.video_spec(source, spec(action="motion", reference_ids=[REFERENCE], end=97), {REFERENCE: change})
    assert not multi.first_frame and len(multi.references) == 2 and multi.seconds == 5


def _rgb(image: Image.Image, point: tuple[int, int]) -> tuple[int, ...]:
    pixel = image.getpixel(point)
    assert isinstance(pixel, tuple) and len(pixel) >= 3
    return pixel[:3]


def test_movie_patch_and_camera(tmp_path: Path) -> None:
    file = tmp_path / "in.png"
    Image.new("RGB", (448, 252), "red").save(file)
    target = Target("v1", ASSET, (448, 252), 0, 24, "contain", 0)
    source = footage.Footage(target, file, False)
    request = spec(action="camera", variants=[{}], model_id=None, keys=KEYS)
    movie = tmp_path / "movie.mp4"
    footage.camera(source, request, movie)
    assert probe(movie, "mov")["streams"][0]["nb_frames"] == "24"
    base = footage.Footage(target, movie, True)
    change = tmp_path / "blue.png"
    Image.new("RGB", (448, 252), "blue").save(change)
    result = tmp_path / "patch.mp4"
    footage.conform(base, spec(mode="mask", marks=[BOX], feather=8), change, 0, result)
    with Image.open(BytesIO(footage.Footage(target, result, True).still(22))) as edited:
        assert _rgb(edited, (2, 2))[0] > 230
        assert _rgb(edited, (180, 184))[2] > 230
    footage.conform(base, spec(action="motion", end=15), result, 24, tmp_path / "adjusted.mp4")
    assert probe(tmp_path / "adjusted.mp4", "mov")["streams"][0]["nb_frames"] == "15"
    film = tmp_path / "colour.mp4"
    ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=448x252:r=24:d=4", "-c:v", "libx264", "-threads", "2", str(film)])
    footage.conform(base, spec(action="motion", mode="mask", marks=[{**BOX, "note": ""}]), film, 96, tmp_path / "overlay.mp4")
    assert probe(tmp_path / "overlay.mp4", "mov")["streams"][0]["nb_frames"] == "24"


def test_framing_is_a_camera_only_per_placement_setting() -> None:
    plain = spec(action="camera", variants=[{}], model_id=None, keys=KEYS)
    assert "crop" not in plain.persist()
    assert Direction.model_validate({**plain.model_dump(), "crop": 500}).persist() == plain.persist()
    for crop in (-1, 1001, None, "40", True):
        with pytest.raises(ValidationError):
            Direction.model_validate({**plain.model_dump(), "crop": crop})
    with pytest.raises(ValidationError):
        spec(crop=0)
    doc = cut()
    doc.clips[0].fit = "contain"
    with pytest.raises(StudioError, match="camera_crop_fit"):
        bind(doc, plain.model_copy(update={"crop": 250}))


@pytest.mark.parametrize("axis", ["x", "y"])
def test_framing_moves_the_source_and_only_on_the_overflowing_axis(tmp_path: Path, axis: str) -> None:
    plate = tmp_path / "plate.png"
    columns = Image.new("RGB", (420, 140), "green")
    columns.paste("red", (0, 0, 140, 140))
    columns.paste("blue", (280, 0, 420, 140))
    (columns if axis == "x" else columns.transpose(Image.Transpose.TRANSPOSE)).save(plate)
    w, h = (96, 164) if axis == "x" else (164, 96)
    target = Target("v1", ASSET, (w, h), 0, 24, "cover", 0)
    for position, dominant in [(0, 0), (500, 1), (1000, 2)]:
        path = tmp_path / f"take-{position}.mp4"
        request = spec(action="camera", variants=[{}], model_id=None, keys=KEYS, crop=position)
        footage.camera(footage.Footage(target, plate, False), request, path)
        take = footage.Footage(target, path, True)
        for i in (0, 23):
            with Image.open(BytesIO(take.still(i))) as im:
                for xy in [(12, 12), (w // 2, h // 2), (w - 12, h - 12)]:
                    rgb = _rgb(im, xy)
                    assert rgb[dominant] >= 120 and max(v for k, v in enumerate(rgb) if k != dominant) < 12
