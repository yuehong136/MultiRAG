"""Native output, coordinate contract and legacy fingerprint coverage."""

from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from api.media.studio_board import paint
from api.media.studio_protocol import Board, Layer, Pivot


def test_legacy_digest_and_invalid_registration() -> None:
    old = Layer(id="0" * 32, kind="image", asset_id="3" * 32)
    assert "pivot" not in old.model_dump()
    pivot = {"x": 0, "y": 500, "angle": -45}
    assert Layer.model_validate({**old.model_dump(), "pivot": pivot}).model_dump()["pivot"] == pivot
    patches: list[dict[str, object]] = [{"x": -1}, {"y": 1001}, {"angle": 181}, {"angle": -181}, {"angle": True}, {"angle": 1.5}, {"rad": 1}]
    for patch in patches:
        with pytest.raises(ValidationError):
            Pivot.model_validate({**pivot, **patch})
    with pytest.raises(ValidationError):
        Layer.model_validate({"id": old.id, "kind": "rect", "pivot": pivot})


@pytest.mark.parametrize(("angle", "point"), [(90, (640, 470)), (-90, (640, 250)), (0, (750, 360)), (180, (530, 360))])
def test_native_rotation_uses_layer_local_pin_and_preserves_alpha(tmp_path: Path, angle: int, point: tuple[int, int]) -> None:
    # At x=0.5, y=0.45, w=0.125, h=0.1, left-centre is (640,360).
    source, dest = tmp_path / "sprite.png", tmp_path / "art.png"
    with Image.new("RGBA", (160, 72)) as bitmap:
        ImageDraw.Draw(bitmap).rectangle((40, 0, 159, 71), fill="#ff0000")
        bitmap.save(source)
    image = Layer(id="0" * 32, kind="image", asset_id="1" * 32, x=500, y=450, width=125, height=100, opacity=50, pivot=Pivot(x=0, y=500, angle=angle))
    paint(Board(color="#000000", layers=[image]), {"1" * 32: source}, dest)
    with Image.open(dest) as result:
        assert result.getpixel(point) == (128, 0, 0, 255)
        assert result.getpixel((640, 360)) == (0, 0, 0, 255)
        if angle:
            assert result.getpixel((750, 360)) == (0, 0, 0, 255)
