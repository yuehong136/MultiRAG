from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.db.db_models import ImageBatch
from api.db.services import image_generation_service as service
from api.db.services.image_request import GenerationRequest, ImageGenerationError
from core.llm.image_generation import Base, FluxImage, GeneratedImage, ImageResult, OpenAIImage, VolcEngineImage, WanImage

REQUEST: dict[str, Any] = {"request_id": "ui-1234567", "model_id": "a" * 32, "prompt": " a kite "}
BASE = "b" * 32
MASK = "c" * 32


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
        request.check_model(OpenAIImage)


def test_model_capabilities_and_fingerprint() -> None:
    request = GenerationRequest.model_validate({**REQUEST, "image_ids": [BASE], "mask_file_id": MASK})
    assert request.prompt == "a kite"
    request.check_model(OpenAIImage)
    with pytest.raises(ImageGenerationError, match="mask_unsupported"):
        request.check_model(VolcEngineImage)
    with pytest.raises(ImageGenerationError, match="invalid_parameters"):
        GenerationRequest.model_validate({**REQUEST, "params": {"optimize_prompt_options": {"timeout": 3}}}).check_model(VolcEngineImage)
    with pytest.raises(ImageGenerationError, match="single_reference_required"):
        GenerationRequest.model_validate({**REQUEST, "params": {"layer_decomposition": True}}).check_model(VolcEngineImage)
    with pytest.raises(ImageGenerationError, match="too_many_references"):
        GenerationRequest.model_validate({**REQUEST, "image_ids": [f"{x:032x}" for x in range(11)]}).check_model(VolcEngineImage)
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
        request.check_model(driver)


def test_stale_job_gets_no_automatic_resubmission() -> None:
    row = ImageBatch(state="running", created_at=datetime.now(UTC) - timedelta(hours=1))
    response = service.view(row)
    assert response["state"] == "unknown" and response["error_code"] == "outcome_unknown"
    assert row.state == "running"
    assert not {"fingerprint", "tenant_id", "owner_id"} & response.keys()


async def test_cleanup_only_partially_stored_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[str] = []
    deleted: list[tuple[str, list[str]]] = []

    def store(owner: str, data: bytes, mime: str, name: str) -> dict[str, str]:
        if stored:
            raise RuntimeError("storage error")
        stored.append(name)
        return {"id": BASE}

    monkeypatch.setattr(service, "store_runtime_image", store)
    monkeypatch.setattr(service.FileService, "remove_runtime_uploads", lambda owner, ids: deleted.append((owner, ids)))
    with pytest.raises(RuntimeError, match="storage error"):
        await service._save(ImageBatch(owner_id="owner"), ImageResult([GeneratedImage(b"png", "image/png")] * 2))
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
