from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.db.db_models import ImageBatch
from api.db.services import image_generation_service as service
from api.db.services.image_request import GenerationRequest, ImageGenerationError
from common.image_providers import MODELS
from core.llm.image_generation import Base, FluxImage, GeneratedImage, ImageResult, OpenAIImage, VolcEngineImage, WanImage

REQUEST: dict[str, Any] = {"request_id": "ui-1234567", "model_id": "a" * 32, "prompt": " a kite "}
BASE = "b" * 32
MASK = "c" * 32
OPENAI = "gpt-image-2.6-sunburst"
ARK = "doubao-seedream-5-5-261028"


@pytest.mark.parametrize(
    "item",
    [
        {"tenant_id": "claimed"},
        {"owner_id": "claimed"},
        {"source": "agent"},
        {"session_id": BASE},
        {"chat_id": BASE, "session_id": MASK},
        {"image_ids": [BASE, BASE]},
        {"image_ids": [BASE], "mask_file_id": BASE},
        {"mask_file_id": MASK},
        {"image_ids": ["https://example.invalid/image"]},
        {"image_ids": ["A" * 32]},
        {"params": {"n": float("nan")}},
        {"prompt": "\x00"},
    ],
)
def test_reject_untrusted_inputs(item: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        GenerationRequest.model_validate({**REQUEST, **item})


@pytest.mark.parametrize(
    "params",
    [
        {"api_key": "ignored"},
        {"mask": "file"},
        {"image": "url"},
        {"usage_context": {"source": "agent"}},
        {"n": True},
        {"n": 0},
        {"n": 11},
        {"quality": 4},
        {"size": "a" * 1025},
        {"output_format": "jpeg", "background": "transparent"},
    ],
)
def test_only_driver_parameters_are_accepted(params: dict[str, Any]) -> None:
    request = GenerationRequest.model_validate({**REQUEST, "params": params})
    with pytest.raises(ImageGenerationError, match="invalid_parameters"):
        request.check_model(OpenAIImage, OPENAI)


def test_model_capabilities_and_fingerprint() -> None:
    request = GenerationRequest.model_validate({**REQUEST, "image_ids": [BASE], "mask_file_id": MASK})
    assert request.prompt == "a kite"
    request.check_model(OpenAIImage, OPENAI)
    with pytest.raises(ImageGenerationError, match="mask_unsupported"):
        request.check_model(VolcEngineImage, ARK)
    with pytest.raises(ImageGenerationError, match="invalid_parameters"):
        GenerationRequest.model_validate({**REQUEST, "params": {"optimize_prompt_options": {"timeout": 3}}}).check_model(VolcEngineImage, ARK)
    with pytest.raises(ImageGenerationError, match="single_reference_required"):
        GenerationRequest.model_validate({**REQUEST, "params": {"layer_decomposition": True}}).check_model(VolcEngineImage, ARK)
    with pytest.raises(ImageGenerationError, match="too_many_references"):
        GenerationRequest.model_validate({**REQUEST, "image_ids": [f"{x:032x}" for x in range(11)]}).check_model(VolcEngineImage, ARK)
    a = GenerationRequest.model_validate({**REQUEST, "params": {"n": 2, "quality": "low"}, "image_ids": [BASE, MASK]})
    b = GenerationRequest.model_validate({**REQUEST, "params": {"quality": "low", "n": 2}, "image_ids": [BASE, MASK]})
    c = GenerationRequest.model_validate({**REQUEST, "params": {"n": 2, "quality": "low"}, "image_ids": [MASK, BASE]})
    assert a.fingerprint == b.fingerprint != c.fingerprint


@pytest.mark.parametrize(
    ("driver", "options", "images", "mask"),
    [
        (FluxImage, {"width": 1024}, 0, False),
        (FluxImage, {"width": 1024, "height": 1024, "resolution": "1k"}, 1, False),
        (FluxImage, {"resolution": "match_first_image"}, 0, False),
        (FluxImage, {}, 10, True),
        (WanImage, {"size": "4K"}, 1, False),
        (WanImage, {"size": "3200*3200"}, 1, False),
        (WanImage, {"size": "200*400"}, 0, False),
    ],
)
def test_native_combinations_fail_before_reservation(driver: type[Base], options: dict[str, Any], images: int, mask: bool) -> None:
    request = GenerationRequest.model_validate({**REQUEST, "params": options, "image_ids": [f"{index:032x}" for index in range(images)], "mask_file_id": MASK if mask else None})
    with pytest.raises(ImageGenerationError, match="invalid_parameters"):
        request.check_model(driver, MODELS[getattr(driver, "_FACTORY_NAME", "")])


def test_stale_job_gets_no_automatic_resubmission() -> None:
    row = ImageBatch(state="running", created_at=datetime.now(UTC) - timedelta(hours=1))
    response = service.view(row)
    assert response["state"] == "unknown" and response["error_code"] == "outcome_unknown"
    assert row.state == "running"
    assert not {"fingerprint", "tenant_id", "owner_id"} & response.keys()


@pytest.mark.parametrize("edit_candidate", [False, True])
async def test_cleanup_only_partially_stored_outputs(monkeypatch: pytest.MonkeyPatch, edit_candidate: bool) -> None:
    batch = ImageBatch(id="d" * 32, owner_id="owner", tenant_id="tenant")
    expected_origin = {"artwork_tenant_id": "tenant", "artwork_purpose": "edit_candidate", "artwork_batch_id": batch.id} if edit_candidate else None
    stored: list[str] = []
    deleted: list[tuple[str, list[str]]] = []

    def store(owner: str, data: bytes, mime: str, name: str, origin: dict[str, Any] | None) -> dict[str, str]:
        assert owner == batch.owner_id
        assert origin == expected_origin
        if stored:
            raise RuntimeError("storage error")
        stored.append(name)
        return {"id": BASE}

    monkeypatch.setattr(service, "store_runtime_image", store)
    monkeypatch.setattr(service.FileService, "remove_runtime_uploads", lambda owner, ids: deleted.append((owner, ids)))
    with pytest.raises(RuntimeError, match="storage error"):
        await service._save(batch, ImageResult([GeneratedImage(b"png", "image/png")] * 2), edit_candidate=edit_candidate)
    assert deleted == [("owner", [BASE])]


def test_routes_use_authenticated_gallery_and_return_stable_errors(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    gallery = AsyncMock(return_value={"items": [], "next_cursor": None})
    monkeypatch.setattr(service.Gallery, "history", gallery)
    response = client.get("/api/v1/image-generations")
    assert response.status_code == 200 and response.json()["data"]["items"] == []
    assert "no-store" in response.headers["cache-control"]
    assert client.get("/api/v1/image-generations?limit=0").status_code == 422
    assert client.get("/api/v1/image-generations/foreign").status_code == 422
    mock = AsyncMock(side_effect=ImageGenerationError("request_id_conflict", 409))
    monkeypatch.setattr(service.Gallery, "reserve", mock)
    assert client.post("/api/v1/image-generations", json=REQUEST).status_code == 409
    mock.assert_awaited_once()


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("doubao-seedream-4-0-20260415", {"layer_decomposition": True}),
        ("doubao-seedream-4-0-260415", {"background": "transparent"}),
        ("doubao-seedream-4-0-260415", {"size": "1.5K"}),
        ("ep-unknown", {"layer_decomposition": True}),
        ("doubao-seedream-5-0-pro-260628", {"layer_decomposition": True, "layer_decomposition_options": {"max_images": 5}}),
        ("doubao-seedream-5-0-flash-260915", {"layer_decomposition": True, "layer_decomposition_options": {"text_recognition": True}}),
        ("doubao-seedream-5-0-pro-260628", {"size": "3840x2160"}),
        (ARK, {"layer_decomposition_options": {"text_recognition": True}}),
        (ARK, {"layer_decomposition": True, "background": "auto"}),
        (ARK, {"layer_decomposition": True, "size": "1536x1024"}),
        (ARK, {"layer_decomposition": True, "layer_decomposition_options": {"max_images": 101}}),
        ("doubao-seedream-5-0-flash-260915", {"background": "transparent"}),
        (ARK, {"size": "4K"}),
        (ARK, {"size": "256x256"}),
        (ARK, {"size": "8000x200"}),
    ],
)
def test_ark_rejects_unsupported_model_and_mode_combinations(name: str, params: dict[str, Any]) -> None:
    with pytest.raises(ImageGenerationError, match="invalid_parameters"):
        GenerationRequest.model_validate({**REQUEST, "params": params, "image_ids": [BASE]}).check_model(VolcEngineImage, name)


def test_capability_isolation_and_valid_revisions() -> None:
    split = {"layer_decomposition": True, "size": "auto"}
    args = {**REQUEST, "image_ids": [BASE], "prompt": ""}
    for name in ("doubao-seedream-5-0-pro-260628", "doubao-seedream-5-0-flash-260915"):
        GenerationRequest.model_validate({**args, "params": split}).check_model(VolcEngineImage, name)
    legacy = {**REQUEST, "image_ids": [f"{i:032x}" for i in range(14)], "params": {"size": "4K"}}
    GenerationRequest.model_validate(legacy).check_model(VolcEngineImage, "doubao-seedream-4-0-20260415")
    options = {**split, "layer_decomposition_options": {"max_images": 3, "text_recognition": True}}
    GenerationRequest.model_validate({**args, "params": options}).check_model(VolcEngineImage, ARK)
    with pytest.raises(ImageGenerationError, match="model_unavailable"):
        GenerationRequest.model_validate(REQUEST).check_model(FluxImage, "other-flux")
    for size in ("auto", "1536x1024", "3840x2160"):
        GenerationRequest.model_validate({**REQUEST, "params": {"size": size}}).check_model(OpenAIImage, OPENAI)
    for size in ("1025x1024", "1024X1024", "3840x1024", "1024x512", "3856x2160", "3072x3072"):
        with pytest.raises(ImageGenerationError, match="invalid_parameters"):
            GenerationRequest.model_validate({**REQUEST, "params": {"size": size}}).check_model(OpenAIImage, OPENAI)


def test_private_output_hints_ignore_provider_text_and_incomplete_placements() -> None:
    from io import BytesIO

    from PIL import Image

    from api.db.services.image_output import output_hints

    def bitmap(w: int, h: int, detail: dict[str, Any]) -> GeneratedImage:
        buf = BytesIO()
        Image.new("RGBA", (w, h)).save(buf, format="PNG")
        return GeneratedImage(buf.getvalue(), "image/png", detail)

    base = bitmap(120, 80, {"z_index": 0, "url": "not-for-clients"})
    part = bitmap(200, 90, {"size": "1x1", "z_index": 1, "bounding_box": {"absolute": [20, 10, 90, 40]}, "name": "untrusted", "text_recognition": {"text": "hidden"}})
    assert output_hints([part, base], ark_layers=True) == [
        {"width": 200, "height": 90, "layer": {"z_index": 1, "bounds": [20, 10, 90, 40]}},
        {"width": 120, "height": 80, "layer": {"z_index": 0, "bounds": [0, 0, 120, 80]}},
    ]
    flat = output_hints([base, part], ark_layers=False)
    assert flat == [{"width": 120, "height": 80}, {"width": 200, "height": 90}]
    wrong_type = GeneratedImage(part.data, "image/webp", part.details)
    assert output_hints([base, wrong_type], ark_layers=True) == [{**flat[0], "layer_problem": "unsupported_format"}, flat[1]]
    for box in ([0, 0, 121, 10], [True, 0, 10, 10], [20, 0, 10, 10], [0, 2, 9], None, "<html>"):
        part.details["bounding_box"] = {"absolute": box}
        assert output_hints([base, part], ark_layers=True) == flat
    assert output_hints([base, base], ark_layers=True) == [flat[0], flat[0]]
    assert output_hints([GeneratedImage(b"bad", "image/png")], ark_layers=True) == [{}]


def test_output_dimensions_follow_orientation_without_decoding_the_bitmap(monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO

    from PIL import Image, PngImagePlugin

    from api.db.services.image_output import output_hints

    pixels = Image.new("RGB", (120, 80))
    exif = Image.Exif()
    exif[274] = 6
    inputs = []
    for fmt, metadata in (("PNG", {}), ("PNG", {"exif": exif}), ("JPEG", {"exif": exif}), ("PNG", {"exif": b"II*\x00"})):
        data = BytesIO()
        pixels.save(data, fmt, **metadata)
        inputs.append(GeneratedImage(data.getvalue(), f"image/{fmt.lower()}"))

    def no_load(*args: Any, **kwargs: Any) -> None:
        pytest.fail("reading optional layout hints must not decode PNG pixels")

    monkeypatch.setattr(PngImagePlugin.PngImageFile, "load", no_load)
    assert output_hints(inputs, ark_layers=False) == [{"width": 120, "height": 80}, {"width": 80, "height": 120}, {"width": 80, "height": 120}, {}]


def test_ark_screens_original_file_bytes_before_dispatch() -> None:
    from io import BytesIO

    from PIL import Image

    from api.db.services.image_capabilities import image_capabilities
    from common.image_providers import InputImage

    def source(size: tuple[int, int], mode: str = "RGB", kind: str = "PNG") -> InputImage:
        buf = BytesIO()
        Image.new(mode, size).save(buf, format=kind)
        return InputImage(buf.getvalue(), "image/" + kind.lower())

    pro = image_capabilities(VolcEngineImage, "doubao-seedream-5-0-pro-260628")
    latest = image_capabilities(VolcEngineImage, ARK)
    split: dict[str, Any] = {"layer_decomposition": True}
    alpha: dict[str, Any] = {"background": "transparent", "output_format": "png"}
    pro.validate(alpha, 1)
    rgb = source((1024, 256))
    assert not pro.accepts_inputs(alpha, [rgb]) and latest.accepts_inputs(alpha, [rgb])
    assert pro.accepts_inputs(alpha, [source((150, 256), "RGBA")])
    assert pro.accepts_inputs(split, [rgb])
    assert not pro.accepts_inputs(split, [source((511, 512))])
    assert not pro.accepts_inputs(split, [source((512, 512), kind="WEBP")])
    assert pro.accepts_inputs(split, [source((512, 512), kind="JPEG")])
    assert not latest.accepts_inputs({}, [source((1, 256))])
    assert not latest.accepts_inputs({}, [source((15, 241))])
    assert latest.accepts_inputs({}, [source((15, 240))])
    assert not latest.accepts_inputs({}, [InputImage(b"bad", "image/png")])
