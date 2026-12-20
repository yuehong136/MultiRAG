"""Independent checks on the editable foreground and the resulting PNGs."""

from io import BytesIO

import pytest
from PIL import Image
from pydantic import ValidationError

from api.media.artwork_pixels import PixelError, png
from api.media.artwork_protocol import Layers, split_output
from api.media.layout_pixels import layout
from api.media.layout_protocol import SIZES, Board, DraftState, Position

BG, FG, REPLACEMENT = "a" * 32, "b" * 32, "c" * 32


def design() -> DraftState:
    layers = Layers.model_validate(
        split_output(
            [
                {"id": BG, "layer": {"z_index": 0, "bounds": [0, 0, 360, 360]}, "width": 360, "height": 360},
                {"id": FG, "layer": {"z_index": 1, "bounds": [90, 90, 270, 270]}, "width": 180, "height": 180},
            ]
        )
    )
    return DraftState(output=layers, locked=[layers.layers[1].layer_id], boards=[Board(id=name) for name in SIZES])


def load(key: str) -> tuple[bytes, str]:
    if key == FG:
        with Image.new("RGBA", (180, 180), (255, 0, 0, 255)) as tile:
            tile.paste((255, 0, 0, 128), (90, 0, 180, 180))
            return png(tile), "image/png"
    with Image.new("RGBA", (360, 360), {BG: "blue", REPLACEMENT: "lime"}[key]) as fill:
        return png(fill), "image/png"


def test_single_background_preserves_locked_foreground_source_alpha_and_geometry() -> None:
    state = design()
    before = state.model_dump()
    board = state.boards[0]
    original = layout(state, board, {}, None, load)
    changed = layout(state, board, {}, REPLACEMENT, load)
    assert original.layers.layers[1:] == changed.layers.layers[1:]
    assert changed.layers.layers[1].source_file_id == FG
    assert state.model_dump() == before
    with Image.open(BytesIO(original.result)) as left, Image.open(BytesIO(changed.result)) as right:
        assert left.size == right.size == (1080, 1080)
        assert left.getpixel((100, 100)) == (0, 0, 255, 255)
        assert right.getpixel((100, 100)) == (0, 255, 0, 255)
        assert left.getpixel((440, 540)) == right.getpixel((440, 540)) == (255, 0, 0, 255)
        assert left.getpixel((640, 540)) == (128, 0, 127, 255)
        assert right.getpixel((640, 540)) == (128, 127, 0, 255)


@pytest.mark.parametrize("index", [0, 1, 2])
def test_follow_mode_moves_residual_details_with_the_subject_and_only_extends_blank_edges(index: int) -> None:
    state = design()
    board = state.boards[index]
    board.fit = "follow"
    board.positions = [Position(layer_id=state.locked[0], x=0.72, y=0.55, scale=0.8)]

    def with_residual(key: str) -> tuple[bytes, str]:
        if key != BG:
            return load(key)
        with Image.new("RGBA", (360, 360), "blue") as residue:
            residue.paste("yellow", (165, 165, 195, 195))
            return png(residue), "image/png"

    original = layout(state, board, {}, None, with_residual)
    changed = layout(state, board, {}, REPLACEMENT, with_residual)
    assert changed.layers.layers[1:] == original.layers.layers[1:]
    with Image.open(BytesIO(original.background)) as old, Image.open(BytesIO(changed.background)) as new:
        mid = (round(old.width * 0.72), round(old.height * 0.55))
        assert old.getpixel(mid) == (255, 255, 0, 255)
        assert old.getpixel((old.width // 2, old.height // 2)) == old.getpixel((0, 0)) == (0, 0, 255, 255)
        assert old.getextrema()[-1] == (255, 255)
        assert new.getpixel(mid) == new.getpixel((0, 0)) == (0, 255, 0, 255)
    with Image.open(BytesIO(original.result)) as picture:
        assert picture.getpixel((mid[0] - 8, mid[1])) == (255, 0, 0, 255)


def test_visible_layer_outside_is_blocking_near_edge_is_only_a_warning() -> None:
    state = design()
    board = state.boards[0]
    pos = Position(layer_id=state.locked.pop(), x=0.25, y=0.5, scale=1)
    board.positions.append(pos)
    assert layout(state, board, {}, None, load, preview=True).warnings == ["safe_area"]
    pos.x = 0
    for preview in (True, False):
        with pytest.raises(PixelError, match="layer_outside"):
            layout(state, board, {}, None, load, preview=preview)


def test_flat_artwork_never_sends_a_background_or_distorts_a_wide_contain() -> None:
    state = DraftState(output=None, boards=[Board(id=name, fit="contain", color="#ffff00") for name in SIZES])
    board = state.boards[1]
    base = {"kind": "flat", "file_id": BG}
    with pytest.raises(PixelError, match="invalid_geometry"):
        layout(state, board, base, REPLACEMENT, load)
    built = layout(state, board, base, None, load)
    assert built.layers.layers[1].source_file_id == BG
    with Image.open(BytesIO(built.result)) as canvas:
        assert canvas.size == (1920, 1080)
        assert canvas.getpixel((960, 540)) == (0, 0, 255, 255)
        assert canvas.getpixel((417, 540)) == canvas.getpixel((1502, 540)) == (255, 255, 0, 255)
        assert canvas.getpixel((423, 540)) == canvas.getpixel((1496, 540)) == (0, 0, 255, 255)


@pytest.mark.parametrize("invalid", ["duplicate", "unknown", "background", "outside", "nan", "title", "duplicate_boards"])
def test_draft_rejects_invalid_geometry_and_unknown_objects(invalid: str) -> None:
    state = design()
    body = state.model_dump(exclude_none=True)
    pos = {"layer_id": state.locked[0], "x": 0.5, "y": 0.5, "scale": 1}
    first = body["boards"][0]
    first["positions"] = [pos]
    if invalid == "duplicate":
        first["positions"].append(pos)
    elif invalid == "unknown":
        pos["layer_id"] = "d" * 32
    elif invalid == "background":
        pos["layer_id"] = body["output"]["layers"][0]["layer_id"]
    elif invalid == "outside":
        pos["y"] = 1.1
    elif invalid == "nan":
        pos["scale"] = float("nan")
    elif invalid == "title":
        first["title"] = "No text layer"
    elif invalid == "duplicate_boards":
        body["boards"][1] = first
    with pytest.raises(ValidationError):
        DraftState.model_validate(body)
