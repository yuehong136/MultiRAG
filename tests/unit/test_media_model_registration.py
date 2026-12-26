"""Regression tests for provider registration, metadata probes and platform model selection."""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS, ConnectionCandidate, ModelRegistration
from api.db.services import model_provider_service as service
from api.db.services.provider_model_resolution import model_config
from api.db.services.provider_verification import verify_model
from api.db.services.tenant_llm_service import TenantLLMService
from common import settings, video_providers
from common.app_config import get_factory_llm_infos
from common.image_providers import MODELS
from common.video_protocol import VIDEO_MODELS, VideoTarget
from core.llm import ImageGenerationModel
from core.llm.image_generation import GeneratedImage, ImageResult


@pytest.fixture(autouse=True)
def configured_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())


_VIDEOS = [(provider, name) for provider, names in VIDEO_MODELS.items() for name in names]


def _credential(provider: str) -> str:
    if provider == "Google Cloud":
        return json.dumps({"google_project_id": "test-project", "google_region": "global", "google_service_account_key": "fixture-only"})
    return "ark-test-key"


def _record(index: int, provider: str, name: str) -> tuple[TenantModel, TenantModelInstance, TenantModelProvider]:
    return (
        TenantModel(id=f"{index:032x}", model_name=name, model_type=MODEL_TYPE_BITS["video_generation"], status="active", extra={}),
        TenantModelInstance(id="b" * 32, instance_name="first", status="active", api_key=_credential(provider), base_url="", region="global" if provider == "Google Cloud" else ""),
        TenantModelProvider(id="c" * 32, provider_name=provider, tenant_id="test-tenant", status="active"),
    )


@pytest.mark.parametrize(("provider", "name"), _VIDEOS)
async def test_draft_and_saved_metadata_checks_preserve_the_selected_credentials(monkeypatch: pytest.MonkeyPatch, provider: str, name: str) -> None:
    record = _record(1, provider, name)
    model, instance, owner = record
    config = TenantLLMService.decode_model_config(model_config(*record, capability="video_generation"))
    assert config["api_key"] == instance.api_key
    for capability in ("chat", "image_generation", "image2text"):
        with pytest.raises(LookupError):
            model_config(*record, capability=capability)

    probe = SimpleNamespace(verify=AsyncMock(), aclose=AsyncMock())
    seen: list[VideoTarget] = []

    def client(target: VideoTarget) -> Any:
        seen.append(target)
        return probe

    monkeypatch.setattr(video_providers, "get_client", client)
    monkeypatch.setattr(service, "_find_provider", AsyncMock(return_value=owner))
    monkeypatch.setattr(service, "instance_for_owner", AsyncMock(return_value=(owner, instance)))
    db = MagicMock(spec=AsyncSession, new=[], dirty=[], deleted=[])
    db.get.return_value = SimpleNamespace(status="1")
    db.scalar.return_value = model
    candidate = ConnectionCandidate(api_key=instance.api_key, region=instance.region, model_ids=[], custom_model=ModelRegistration(model_name=name, model_types=["video_generation"], max_tokens=0))
    result = await service.verify_candidate(db, "test-tenant", provider, candidate)
    assert result == {"verified": True, "model_name": name, "model_type": "video_generation", "verification": "metadata"}
    assert await service.verify_instance(db, "test-tenant", provider, "first") == result
    assert seen == [VideoTarget(provider, name, instance.api_key)] * 2
    assert probe.verify.await_count == probe.aclose.await_count == db.rollback.await_count == 2


@pytest.mark.parametrize(("provider", "name"), _VIDEOS)
def test_mixed_or_misdirected_model_rejected_before_a_probe_of_the_first_selection(provider: str, name: str) -> None:
    assert service.candidate_models(provider, ConnectionCandidate(api_key="fixture", model_ids=[name]))[0].model_types == ["video_generation"]
    for bad_name, types in ((name, ["chat", "video_generation"]), (name, ["image_generation"]), (name, ["chat"]), ("not-supported", ["video_generation"])):
        candidate = ConnectionCandidate(
            api_key="fixture",
            model_ids=[],
            custom_models=[ModelRegistration(model_name="other", model_types=["chat"], max_tokens=0), ModelRegistration(model_name=bad_name, model_types=types, max_tokens=0)],
        )
        with pytest.raises(ValueError, match="video"):
            service.candidate_models(provider, candidate)


def test_active_video_models_are_listed_without_exposing_secrets(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    rows = [_record(index, provider, name) for index, (provider, name) in enumerate(_VIDEOS, start=1)]
    repair = AsyncMock(return_value=False)
    monkeypatch.setattr(service, "repair_missing_model_types", repair)
    monkeypatch.setattr(service, "models_for_owner", AsyncMock(return_value=rows))
    monkeypatch.setattr(service, "inventory_owner_name", AsyncMock(return_value="fixture"))
    result = client.get("/api/v1/models", params={"model_type": "video_generation"})
    repair.assert_awaited_once()
    assert repair.await_args.args[1] == "user-unit" and repair.await_args.kwargs == {"instance_id": None}
    assert result.status_code == 200
    items = result.json()["data"]["items"]
    assert [(item["provider_name"], item["name"]) for item in items] == _VIDEOS
    assert all("image_generation" not in item and item["model_types"] == ["video_generation"] and item["effective_status"] == "active" for item in items)
    assert "fixture-only" not in result.text and "ark-test-key" not in result.text
    assert not client.get("/api/v1/models", params={"model_type": "chat"}).json()["data"]["items"]


@pytest.mark.parametrize(("provider", "name"), list(MODELS.items()))
async def test_image_connection_uses_the_declared_probe(provider: str, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    declaration = ModelRegistration(model_name=name, model_types=["image_generation"], max_tokens=0)
    candidate = ConnectionCandidate(api_key="fixture") if provider == "BFL" else ConnectionCandidate(api_key="fixture", model_ids=[], custom_model=declaration)
    assert service.candidate_models(provider, candidate) == [declaration]
    driver = ImageGenerationModel[provider]
    generate = AsyncMock(return_value=ImageResult([GeneratedImage(b"synthetic", "image/png")]))
    monkeypatch.setattr(driver, "async_generate", generate)
    if provider == "Kling":
        metadata = AsyncMock(return_value={"code": 0, "data": []})
        monkeypatch.setattr("common.image_providers.transport.call", metadata)
        assert (await verify_model(provider, "fixture", "", declaration))["verification"] == "metadata"
        metadata.assert_awaited_once()
        assert metadata.call_args.args[1].startswith("https://api-beijing.klingai.com/tasks?external_task_ids=")
        assert len(metadata.call_args.args) == 3
        generate.assert_not_awaited()
        return
    assert (await verify_model(provider, "fixture", "", declaration))["model_type"] == "image_generation"
    generate.assert_awaited_once_with("A plain blue square", **driver.PROBE_PARAMS)
