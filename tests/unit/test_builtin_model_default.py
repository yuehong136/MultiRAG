"""Configured TEI defaults have a display identity without a selectable model ID."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import DEFAULT_MODEL_FIELDS, MODEL_TYPE_BITS
from api.db.services import model_provider_service
from common import settings


def test_builtin_tei_does_not_inherit_credentials_from_settings_or_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.llm.embedding import BuiltinEmbed, HuggingFaceEmbed

    name = "org/embedding"
    base = "https://tei.invalid/proxy"
    monkeypatch.setenv("COMPOSE_PROFILES", "tei-cpu")
    monkeypatch.setenv("TEI_MODEL", name)
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"api_key": "shared-fixture", "base_url": base + "/embed"})
    registered = HuggingFaceEmbed("instance-fixture", name, base_url=base)
    builtin = BuiltinEmbed("caller-fixture", name)
    with patch("core.llm.embedding._post_embedding") as post:
        post.return_value.json.return_value = [[0, 1]]
        for driver in (registered, builtin, registered):
            driver.encode_queries("query")
    assert post.call_count == 3
    assert all(call.args == (base + "/embed",) and call.kwargs["allow_redirects"] is False for call in post.call_args_list)
    assert [call.kwargs["headers"].get("Authorization") for call in post.call_args_list] == ["Bearer instance-fixture", None, "Bearer instance-fixture"]


@pytest.mark.parametrize("reference", ["org/embedding", "org/embedding@Builtin", "org/name@revision"])
async def test_unregistered_tei_default_has_readonly_display_identity(monkeypatch: pytest.MonkeyPatch, reference: str) -> None:
    name = reference.removesuffix("@Builtin")
    monkeypatch.setenv("COMPOSE_PROFILES", "milvus,tei-cpu")
    monkeypatch.setenv("TEI_MODEL", name)
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "Builtin"}])
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"api_key": "", "base_url": "http://tei.invalid"})
    owner = Tenant(
        status="1",
        **{field: reference if capability == "embedding" else "" for capability, field in DEFAULT_MODEL_FIELDS.items()},
        **{"tenant_" + field: None for field in DEFAULT_MODEL_FIELDS.values()},
    )
    db = AsyncSession()
    monkeypatch.setattr(db, "get", AsyncMock(return_value=owner))
    monkeypatch.setattr(model_provider_service, "models_for_owner", AsyncMock(return_value=[]))
    result = await model_provider_service.defaults_for_owner(db, "tenant")
    embedding = next(item for item in result["models"] if item["model_type"] == "embedding")
    assert embedding == {"model_type": "embedding", "model_id": "", "enable": True, "model_provider": "Builtin", "model_instance": "default", "model_name": name}


@pytest.mark.parametrize(
    ("profile", "configured", "reference"),
    [("milvus", "model", "model"), ("tei-cpu", "other", "model"), ("tei-cpu", "", ""), ("tei-cpu", "model", "model@Other"), ("not-tei-cpu", "model", "model"), ("tei-", "model", "model")],
)
async def test_unmatched_configuration_does_not_claim_builtin_identity(monkeypatch: pytest.MonkeyPatch, profile: str, configured: str, reference: str) -> None:
    monkeypatch.setenv("COMPOSE_PROFILES", profile)
    monkeypatch.setenv("TEI_MODEL", configured)
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [{"name": "Builtin"}, {"name": "Other"}])
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"api_key": "", "base_url": "http://tei.invalid"})
    owner = Tenant(
        status="1",
        **{field: reference if capability == "embedding" else "" for capability, field in DEFAULT_MODEL_FIELDS.items()},
        **{"tenant_" + field: None for field in DEFAULT_MODEL_FIELDS.values()},
    )
    db = AsyncSession()
    monkeypatch.setattr(db, "get", AsyncMock(return_value=owner))
    monkeypatch.setattr(model_provider_service, "models_for_owner", AsyncMock(return_value=[]))
    result = await model_provider_service.defaults_for_owner(db, "tenant")
    assert result == {"models": []}


@pytest.mark.parametrize("registered", [False, True])
async def test_registered_default_never_becomes_a_builtin_placeholder(monkeypatch: pytest.MonkeyPatch, registered: bool) -> None:
    monkeypatch.setenv("COMPOSE_PROFILES", "tei-cpu")
    monkeypatch.setenv("TEI_MODEL", "model")
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"api_key": "", "base_url": "http://tei.invalid"})
    owner = Tenant(
        status="1",
        **{field: "model" if capability == "embedding" else "" for capability, field in DEFAULT_MODEL_FIELDS.items()},
        **{"tenant_" + field: "a" * 32 if field == "embd_id" else None for field in DEFAULT_MODEL_FIELDS.values()},
    )
    row = (
        TenantModel(id="a" * 32, model_name="registered", model_type=MODEL_TYPE_BITS["embedding"], status="active", extra={}),
        TenantModelInstance(id="b" * 32, instance_name="local", api_key="fixture", status="active"),
        TenantModelProvider(id="c" * 32, provider_name="OpenAI", status="active"),
    )
    db = AsyncSession()
    monkeypatch.setattr(db, "get", AsyncMock(return_value=owner))
    monkeypatch.setattr(model_provider_service, "models_for_owner", AsyncMock(return_value=[row] if registered else []))
    result = await model_provider_service.defaults_for_owner(db, "tenant")
    if registered:
        assert result["models"] == [{"model_type": "embedding", "model_id": "a" * 32, "model_provider": "OpenAI", "model_instance": "local", "model_name": "registered", "enable": True}]
    else:
        assert result == {"models": []}


@pytest.mark.parametrize("endpoint", ["", "bad://host", "http://user:secret@tei.invalid", "https://tei.invalid:99999", "http://[broken", "https://tei.invalid/?secret=foo"])
def test_tei_endpoint_must_be_configured_without_secrets(endpoint: str) -> None:
    assert settings.builtin_embedding_endpoint(endpoint) == ""


def test_tei_identity_preserves_revision_and_opaque_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.orm import Session

    from api.db.services.knowledgebase_service import resolve_embedding_spaces

    name = "org/embedding @revision"
    monkeypatch.setenv("COMPOSE_PROFILES", "postgres, tei-cpu")
    monkeypatch.setenv("TEI_MODEL", name)
    refs = [name, name + "@Builtin", name + "@default@Builtin", "org/embedding@Builtin"]
    with Session() as db:
        identities = resolve_embedding_spaces(db, [("tenant", None, ref) for ref in refs])
    assert identities[:3] == [("builtin", name)] * 3
    assert identities[-1] != identities[0]
    for reserved in ("a" * 32, "123", "model:" + "a" * 32):
        monkeypatch.setenv("TEI_MODEL", reserved)
        assert not settings.builtin_embedding_name(reserved)
