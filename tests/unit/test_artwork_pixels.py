"""Independent pixel and wire checks for a non-billable layer edit."""

import hashlib
import json
from copy import deepcopy
from io import BytesIO
from typing import Any

import pytest
from PIL import Image
from pydantic import ValidationError

from api.db.services.image_request import GenerationRequest
from api.media.artwork_pixels import PixelError, caption_image, decode, fonts, png, render
from api.media.artwork_protocol import ArtworkContext, Caption, Layers, split_output


def test_artwork_flags_use_typed_tenant_rollout_and_require_previous_stages(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services import artwork_store
    from common.app_config import AppConfig

    config = AppConfig()
    monkeypatch.setattr(artwork_store, "get_app_config", lambda: config)
    assert not artwork_store.enabled("alice")
    config = AppConfig.model_validate({"image_artwork": {"read": "alice, bob", "write": ["alice", "carol"], "render": "*"}})
    assert artwork_store.enabled("alice", "render")
    assert artwork_store.enabled("bob") and not artwork_store.enabled("bob", "render")
    assert not artwork_store.enabled("carol", "write")
    assert not artwork_store.enabled("alice", "unsupported")
    assert artwork_store.enabled_tenants("render") == frozenset({"alice"})
    config = AppConfig.model_validate({"image_artwork": {"read": "*", "write": "*", "render": "*"}})
    assert artwork_store.enabled_tenants("render") is None
    config = AppConfig.model_validate({"image_artwork": {"read": "*", "write": "*", "render": "bob"}})
    assert artwork_store.enabled_tenants("render") == frozenset({"bob"})
    config = AppConfig.model_validate({"image_artwork": {"read": "carol", "write": "*", "render": "bob"}})
    assert artwork_store.enabled_tenants("render") == frozenset()


def layout() -> dict[str, Any]:
    return split_output(
        [
            {"id": "a" * 32, "layer": {"z_index": 4, "bounds": [1, 2, 5, 4]}, "width": 8, "height": 4},
            {"id": "b" * 32, "layer": {"z_index": 0, "bounds": [0, 0, 8, 8]}, "width": 8, "height": 8},
        ]
    )


def source(file_id: str) -> tuple[bytes, str]:
    image = Image.new("RGBA", (8, 8), "blue") if file_id.startswith("b") else Image.new("RGBA", (8, 4), (255, 0, 0, 128))
    return png(image), "image/png"


def pixels(value: dict[str, Any]) -> Image.Image:
    data, width, height = render(value, source, "export")
    assert (width, height) == (8, 8)
    return Image.open(BytesIO(data))


def test_private_ocr_is_bounded_opt_in_and_does_not_follow_styles_or_links(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.db_models import ImageBatch
    from api.db.services import artwork_suggestions
    from common.image_providers import GeneratedImage

    batch = ImageBatch(tenant_id="t", source="studio", provider="VolcEngine", saved=True, params={"layer_decomposition": True, "layer_decomposition_options": {}})
    sources = [{"id": str(i), "layer": {"z_index": i}} for i in range(7)]

    def layer(value: Any) -> GeneratedImage:
        return GeneratedImage(b"data", "image/png", {"text_recognition": {"text": value, "lines": [{"runs": [{"font": "untrusted"}]}]}})

    provider = [layer("A" * 4096) for _ in sources]
    monkeypatch.setattr(artwork_suggestions, "enabled", lambda *_: True)
    assert artwork_suggestions.collect(batch, sources, provider) == {}
    batch.params["layer_decomposition_options"]["text_recognition"] = True
    result = artwork_suggestions.collect(batch, sources, provider)
    assert set(result) == {"1", "2", "3", "4"}
    assert sum(map(len, result.values())) == 16384
    unsafe = [layer(s) for s in ("background", "<svg/>", "https://invalid", "\u202eunsafe", "B" * 4097, 32, " \r\n ")]
    assert artwork_suggestions.collect(batch, sources, unsafe) == {}
    batch.source = "chat"
    assert artwork_suggestions.collect(batch, sources, provider) == {}
    batch.source = "studio"
    monkeypatch.setattr(artwork_suggestions, "enabled", lambda *_: False)
    assert artwork_suggestions.collect(batch, sources, provider) == {}


def test_legacy_fingerprint_explicit_context_and_reference_order() -> None:
    request = GenerationRequest(request_id="legacy-1", model_id="a" * 32, image_ids=["a" * 32, "b" * 32], prompt=" x ")
    original: dict[str, Any] = {
        "request_id": "legacy-1",
        "model_id": "a" * 32,
        "prompt": "x",
        "image_ids": ["a" * 32, "b" * 32],
        "source": "studio",
        "chat_id": None,
        "session_id": None,
        "params": {},
        "mask_file_id": None,
    }
    assert request.fingerprint == hashlib.sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert GenerationRequest.model_validate({**original, "artwork_context": None}).fingerprint == request.fingerprint
    context: dict[str, Any] = {
        "schema_version": 1,
        "artwork_id": "c" * 32,
        "parent_version_id": "d" * 32,
        "operation": "edit",
        "inputs": [{"role": "base", "file_id": "a" * 32, "version_id": "d" * 32}, {"role": "reference", "file_id": "b" * 32, "version_id": None}],
    }
    assert GenerationRequest.model_validate({**original, "artwork_context": context}).fingerprint != request.fingerprint
    change: dict[str, Any]
    for change in (
        {"schema_version": True},
        {"artwork_id": None},
        {"inputs": context["inputs"][::-1]},
        {"parent_version_id": "e" * 32},
        {"operation": "generate"},
        {"inputs": []},
        {"operation": "split"},
        {"extra": 1},
    ):
        with pytest.raises(ValidationError):
            ArtworkContext.model_validate({**context, **change})
    for change in ({"image_ids": original["image_ids"][::-1]}, {"source": "chat"}, {"mask_file_id": "e" * 32}, {"params": {"layer_decomposition": True}}):
        with pytest.raises(ValidationError):
            GenerationRequest.model_validate({**original, "artwork_context": context, **change})


def test_scaled_crop_rotates_about_center_then_translates_and_clips() -> None:
    value = layout()
    assert value["kind"] == "layers"
    background, top = value["layers"]
    top["opacity"] = 0.5
    image = pixels(value)
    assert image.getpixel((1, 2)) == (64, 0, 191, 255)
    assert image.getpixel((4, 3)) == (64, 0, 191, 255)
    assert image.getpixel((5, 3)) == (0, 0, 255, 255)
    background["visible"] = False
    top["transform"].update(rotate_deg=90, dx=1, dy=-2)
    image = pixels(value)
    assert image.getbbox() == (3, 0, 5, 3)
    assert image.getpixel((4, 1)) == (255, 0, 0, 64)
    top["transform"].update(dx=0, dy=0, scale_x=2, scale_y=0.5)
    assert pixels(value).getbbox() in ((2, 0, 3, 7), (3, 0, 4, 7))
    top["visible"] = False
    assert pixels(value).getbbox() is None


def test_order_orientation_and_real_payload_mismatch() -> None:
    value = layout()
    copy = deepcopy(value["layers"][1])
    copy.update(layer_id="c" * 32, source_file_id="c" * 32, z_index=2)
    value["layers"].append(copy)

    def load(file_id: str) -> tuple[bytes, str]:
        return (png(Image.new("RGB", (8, 4), "white")), "image/png") if file_id == "c" * 32 else source(file_id)

    def pixel() -> Any:
        return Image.open(BytesIO(render(value, load, "export")[0])).getpixel((2, 2))

    assert pixel() == (255, 127, 127, 255)
    copy["z_index"] = 5
    assert pixel() == (255, 255, 255, 255)
    value["layers"][1]["source_width"] = 4
    with pytest.raises(PixelError, match="invalid_geometry"):
        pixel()
    data = BytesIO()
    source_image = Image.new("RGB", (6, 4), "red")
    exif = source_image.getexif()
    exif[274] = 6
    source_image.save(data, format="JPEG", exif=exif)
    assert decode(data.getvalue(), "image/jpeg", (4, 6)).size == (4, 6)
    with pytest.raises(PixelError, match="unsupported_format"):
        decode(data.getvalue(), "image/png")


def test_mutated_manifest_rejected_and_invalid_metadata_downgraded() -> None:
    parent = Layers.model_validate(layout())
    for field, value in (
        ("z_index", 0),
        ("visible", 1),
        ("bounds", [0, 0, 0, 4]),
        ("opacity", float("nan")),
        ("source_width", 32769),
        ("bounds", [0, 0, 9, 4]),
        ("mode", "text"),
        ("text", None),
        ("style", "url(x)"),
    ):
        data = parent.model_dump(exclude_none=True)
        data["layers"][1][field] = value
        with pytest.raises(ValidationError):
            Layers.model_validate(data)
    data = parent.model_dump(exclude_none=True)
    data["layers"][1]["source_file_id"] = "1" * 32
    assert not Layers.model_validate(data).preserves(parent)
    data["layers"][0]["transform"]["dx"] = 1
    with pytest.raises(ValidationError):
        Layers.model_validate(data)
    files = [{"id": "1" * 32, "width": 8, "height": 8, "layer": {"z_index": 0, "bounds": [0, 0, 8, 8]}}, {"id": "2" * 32, "width": 8, "height": 8}]
    assert split_output(files)["reason"] == "missing_geometry"
    assert split_output([{**files[0], "layer_problem": "unsupported_format"}, files[1]])["reason"] == "unsupported_format"
    files[1]["layer"] = files[0]["layer"]
    assert split_output(files)["reason"] == "invalid_geometry"
    files[1].update(layer={"z_index": 1, "bounds": [0, 0, 8, 8]}, width=8000, height=8000)
    assert split_output(files)["reason"] == "over_budget"


def test_text_limits_font_allowlist_and_explicit_line_alignment() -> None:
    body = {"font_key": "unknown", "value": "Aa\nA", "size_px": 16, "line_height_px": 24, "align": "right", "color": "#ab1234"}
    with pytest.raises(PixelError, match="font_unavailable"):
        caption_image(Caption.model_validate(body), 100, 100)
    for change in ({"value": "foo\x00bar"}, {"font_key": "https://font"}, {"color": "url(x)"}, {"size_px": 4096}):
        with pytest.raises(ValidationError):
            Caption.model_validate({**body, **change})
    if fonts():
        value = Caption.model_validate({**body, "font_key": next(iter(fonts()))})
        image = caption_image(value, 100, 100)
        bounds = image.getbbox()
        assert bounds and bounds[0] > 60 and bounds[1] > 25 and bounds[3] < 75
        with pytest.raises(PixelError, match="text_overflow"):
            caption_image(value, 5, 20)
        with pytest.raises(PixelError, match="unsupported_glyph"):
            caption_image(value.model_copy(update={"value": "\U0010ffff"}), 100, 100)
