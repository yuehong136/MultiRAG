"""Verify the three independent inheritance chains and their authority boundaries."""

from typing import Any

import pytest
from PIL import Image
from pydantic import ValidationError

from api.db.services import artwork_store
from api.media.artwork_pixels import PixelError, png
from api.media.layout_pixels import layout
from api.media.layout_protocol import SIZES
from api.media.series_binding import Product, bind, resolve, validate_row
from api.media.series_protocol import Changes, DataRow, Placement, Sheet, StartRun
from api.media.template_protocol import FieldChoice
from common.app_config import AppConfig
from tests.unit.test_image_templates import caption, template, with_title
from tests.unit.test_layout_pixels import REPLACEMENT, design, load


def test_project_assets_need_all_free_stages_but_no_paid_rollout(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AppConfig.model_validate({"image_artwork": dict.fromkeys(["read", "write", "render", "layouts", "templates", "series", "project_assets"], "*")})
    monkeypatch.setattr(artwork_store, "get_app_config", lambda: cfg)
    assert artwork_store.enabled("me", "project_assets") and not artwork_store.enabled("me", "background")
    for step in ["read", "write", "render", "layouts", "templates", "series", "project_assets"]:
        with monkeypatch.context() as patch:
            patch.setattr(cfg.image_artwork, step, frozenset({"someone"}))
            assert not artwork_store.enabled("me", "project_assets")
            assert artwork_store.enabled("me", "series") == (step == "project_assets")


def test_override_caption_does_not_reset_movement_visibility_or_siblings() -> None:
    base = with_title()
    base.locked = []
    saved = template(base, FieldChoice(role="headline", layer_id=base.headline_id), FieldChoice(role="date", caption=caption()))
    assert saved.output and saved.headline_id
    title = saved.headline_id
    item = saved.output.layers[1].layer_id
    before = saved.model_dump()
    row = DataRow(id="c" * 32, alias="A", selected=list(SIZES))
    assert resolve(saved, row, "wide").values[title] == "Wide"
    row.values[title] = "Shared"
    row.visibility[item] = False
    row.overrides["wide"] = Changes(values={title: "Banner"}, positions={title: Placement(x=0.23, y=0.51, scale=0.9)}, visibility={item: True})
    row.values[title] = "Changed"
    assert [resolve(saved, row, slot).values[title] for slot in SIZES] == ["Changed", "Banner", "Changed"]
    row.overrides["wide"].values.clear()
    wide, board = bind(saved, row, "wide", {})
    square, _ = bind(saved, row, "square", {})
    assert square.output and wide.output and wide.template
    assert wide.template.fields[0].caption.value == "Changed" and board.positions[0].y == 0.51
    assert wide.output.layers[1].visible and not square.output.layers[1].visible
    assert saved.model_dump() == before


def test_product_keeps_aspect_and_anchor_and_uses_original_file() -> None:
    base = design()
    product = base.locked.pop()
    saved = template(base, FieldChoice(role="date", caption=caption()))
    assert saved.template
    before = saved.model_dump()
    row = DataRow(id="1" * 32, alias="A", selected=list(SIZES), products={product: "2" * 32})

    def lookup(key: str) -> tuple[bytes, str]:
        if key == REPLACEMENT:
            with Image.new("RGBA", (300, 120), "red") as tile:
                return png(tile), "image/png"
        return load(key)

    for slot in SIZES:
        draft, board = bind(saved, row, slot, {"2" * 32: Product(REPLACEMENT, 300, 120)})
        result = layout(draft, board, {}, None, lookup, preview=True)
        placed = result.placements[0]
        assert placed["x"] == saved.template.boxes[slot][product].x
        assert placed["width"] * SIZES[slot][0] / (placed["height"] * SIZES[slot][1]) == pytest.approx(2.5)
        assert result.layers.layers[1].source_file_id == REPLACEMENT
    assert before == saved.model_dump()


def test_missing_text_blocks_just_one_format() -> None:
    saved = template(design(), FieldChoice(role="date", caption=caption()))
    assert saved.template
    row = DataRow(id="1" * 32, alias="B", selected=["square"], overrides={"wide": Changes(values={saved.template.fields[0].layer_id: " "})})
    bind(saved, row, "square", {})
    with pytest.raises(PixelError, match="field_required"):
        bind(saved, row, "wide", {})


@pytest.mark.parametrize("key", ["visibility", "positions", "values", "products"])
def test_client_cannot_modify_locked_original(key: str) -> None:
    saved = template(design(), FieldChoice(role="date", caption=caption()))
    row = DataRow(id="1" * 32, alias="B", selected=["square"])
    getattr(row, key)[saved.locked[0]] = "0" * 32
    with pytest.raises(PixelError, match="template_locked"):
        validate_row(saved, row)


def test_strict_ids_sizes_and_no_external_sources_or_paid_calls() -> None:
    row: dict[str, Any] = {"id": "1" * 32, "alias": "A", "selected": ["square"]}
    for rows in ([row, row], [{**row, "selected": ["wide"] * 2}], [{**row, "background_id": "https://example.com"}], [{**row, "id": f"{i:032x}"} for i in range(11)]):
        with pytest.raises(ValidationError):
            Sheet.model_validate({"name": "Series", "rows": rows})
    with pytest.raises(ValidationError):
        StartRun.model_validate({"revision": 1, "request_id": "check_series", "plans": {"a" * 32: "b" * 64}, "max_calls": 1})
