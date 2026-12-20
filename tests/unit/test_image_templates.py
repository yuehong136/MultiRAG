"""Template snapshots, anchor invariance, field scopes and full-size glyph protection."""

import pytest
from PIL import Image
from pydantic import ValidationError

from api.media.artwork_pixels import PixelError, fonts, png
from api.media.artwork_protocol import Caption
from api.media.layout_pixels import layout
from api.media.layout_protocol import DraftState, Position
from api.media.template_binding import freeze, validate_fill
from api.media.template_protocol import FieldChoice, NewTemplate
from tests.unit.test_layout_pixels import BG, FG, REPLACEMENT, design, load


def caption(value: str = "07.21") -> Caption:
    return Caption(value=value, size_px=48, line_height_px=80, color="#222222", font_key=next(iter(fonts())), align="center")


def template(state: DraftState, *fields: FieldChoice) -> DraftState:
    return freeze(state, "9" * 32, NewTemplate(request_id="new-image", draft_id="a" * 32, revision=1, name="Original", fields=list(fields), protected_ids=state.locked))


def with_title() -> DraftState:
    state = design()
    assert state.output
    item = state.output.layers[-1].model_copy(deep=True)
    item.layer_id, item.z_index, item.mode = "4" * 32, 2, "text"
    item.bounds = [20, 20, 340, 100]
    item.text = caption("New")
    state.output.layers.append(item)
    state.headline_id = item.layer_id
    state.boards[1].title = "Wide"
    state.boards[0].positions.append(Position(layer_id=state.locked[0], x=0.46, y=0.56, scale=0.7))
    return state


def test_added_field_preserves_center_size_and_override_even_after_changing_scene() -> None:
    original = with_title()
    frozen = template(original, FieldChoice(role="headline", layer_id=original.headline_id), FieldChoice(role="date", caption=caption()))
    assert frozen.template and original.template is None
    assert frozen.template.fields[0].overrides == {"wide": "Wide"}
    changed = frozen.model_copy(deep=True)
    assert changed.template
    changed.template.fields[0].caption.value = "Shared"
    changed.template.fields[1].overrides["square"] = "06.21"
    validate_fill(frozen, changed)
    for board, saved in zip(original.boards, changed.boards, strict=True):
        before = layout(original, board, {}, None, load, preview=True)
        after = layout(changed, saved, {}, REPLACEMENT, load, preview=True)
        for old, new in zip(before.placements, after.placements[:2], strict=True):
            for key in ("x", "y", "width", "height"):
                assert new[key] == pytest.approx(old[key])
        assert after.layers.layers[1].source_file_id == FG
        headline, date = after.layers.layers[2:]
        assert headline.text and headline.text.value == ("Wide" if saved.id == "wide" else "Shared")
        assert date.text and date.text.value == ("06.21" if saved.id == "square" else "07.21")
        assert list(after.extra_sources) == [date.layer_id]
    assert original.boards[1].title == "Wide"


@pytest.mark.parametrize("change", ["position", "font", "role", "locks", "source", "boxes", "omit", "extra"])
def test_protection_is_enforced_even_if_ui_is_bypassed(change: str) -> None:
    original = template(design(), FieldChoice(role="headline", caption=caption(), movable=False))
    altered = original.model_copy(deep=True)
    assert altered.template and altered.output
    if change == "position":
        altered.boards[0].positions.append(Position(layer_id=altered.locked[0], x=0.2, y=0.7, scale=1.0))
    elif change == "font":
        altered.template.fields[0].caption.size_px += 1
    elif change == "role":
        altered.template.fields[0].role = "text"
    elif change == "locks":
        altered.locked = []
    elif change == "boxes":
        altered.template.boxes["wide"][altered.locked[0]].x = 0.4
    elif change == "source":
        altered.output.layers[1].source_file_id = "c" * 32
    elif change == "omit":
        altered.template = None
    else:
        altered.boards[0].positions.append(Position(layer_id=altered.template.fields[0].layer_id, x=0.4, y=0.5, scale=1))
    with pytest.raises(PixelError, match="template_locked"):
        validate_fill(original, altered)


def test_overlap_measures_glyph_alpha_not_just_bounding_rectangles() -> None:
    state = template(design(), FieldChoice(role="headline", caption=caption("HI")))
    assert state.template
    field = state.template.fields[0]
    board = state.boards[0]
    board.positions = [Position(layer_id=field.layer_id, x=0.5, y=0.5, scale=1)]

    def cutout(file_id: str) -> tuple[bytes, str]:
        if file_id == FG:
            with Image.new("RGBA", (180, 180), "red") as tile:
                tile.paste((0, 0, 0, 0), (0, 55, 180, 125))
                return png(tile), "image/png"
        return load(file_id)

    for preview in [True, False]:
        assert layout(state, board, {}, None, load, preview=preview).overlap == field.layer_id
        clean = layout(state, board, {}, None, cutout, preview=preview)
        assert clean.overlap is None and clean.layers.layers[1].source_file_id == FG
    board.positions[0].y = 0.13
    assert layout(state, board, {}, None, load, preview=True).overlap is None


def test_overlap_points_to_editable_text_underneath_an_unbound_caption() -> None:
    original = with_title()
    assert original.output
    upper = original.output.layers[-1].model_copy(deep=True)
    upper.layer_id, upper.z_index = "7" * 32, 3
    original.output.layers.append(upper)
    original.locked.clear()
    frozen = template(original, FieldChoice(role="headline", layer_id=original.headline_id))
    assert frozen.template and original.headline_id
    assert layout(frozen, frozen.boards[0], {}, None, load, preview=True).overlap == original.headline_id


def test_flat_template_gets_independent_text_and_never_hallucinates_a_subject() -> None:
    state = design()
    state.output = None
    state.locked = []
    blank = template(state, FieldChoice(role="date", caption=caption()))
    result = layout(blank, blank.boards[1], {"kind": "flat", "file_id": BG}, None, load, preview=True)
    assert len(result.layers.layers) == 3 and result.layers.layers[1].source_file_id == BG and result.layers.layers[-1].text
    with pytest.raises(PixelError, match="invalid_geometry"):
        layout(blank, blank.boards[0], {"kind": "flat", "file_id": BG}, REPLACEMENT, load)


def test_template_rejects_unknown_field_or_wrong_input_and_does_not_truncate_long_values() -> None:
    with pytest.raises(PixelError, match="template_source"):
        template(design(), FieldChoice(role="date", layer_id="d" * 32))
    with pytest.raises(ValidationError):
        FieldChoice(role="date", layer_id=FG, caption=caption())
    with pytest.raises(ValidationError):
        template(design(), FieldChoice(role="date", caption=caption()), FieldChoice(role="date", caption=caption()))
    frozen = template(design(), FieldChoice(role="date", caption=caption("W" * 45)))
    with pytest.raises(PixelError, match="text_overflow"):
        layout(frozen, frozen.boards[0], {}, None, load, preview=True)
