"""Tenant model lifecycle. Callers own the AsyncSession transaction."""

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import UserTenantRole
from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider, UserTenant
from api.db.model_contract import (
    DEFAULT_MODEL_FIELDS,
    MODEL_TYPE_BITS,
    AddModelInput,
    CatalogPreset,
    ConnectionCandidate,
    DiscoveredModel,
    DiscoveryInput,
    InstanceInput,
    InstanceModelInput,
    InstanceModelTypesInput,
    InstancePatch,
    ModelRegistration,
)
from api.db.provider_catalog import model_ranks, provider_order, provider_transport, public_factories, regional_provider
from api.db.services.model_deletion_policy import ModelReference, collect_blocking_model_references
from api.db.services.provider_balance import read_balance, supports_balance
from api.db.services.provider_model_resolution import ModelRecord, model_config, model_records
from api.db.services.somark_settings import public_model_extra, somark_options, validate_options
from api.db.services.somark_settings import validate_connection as validate_somark_connection
from common import settings
from common.constants import StatusEnum, canonical_model_type
from common.video_protocol import VIDEO_MODELS


class ModelProbeFailure(ValueError):
    """A completed provider probe whose failure status is ready for commit."""


class ModelConflict(ValueError):
    """A conflicting identity or reference prevents this operation."""

    def __init__(self, message: str, references: list[ModelReference] | None = None) -> None:
        super().__init__(message)
        self.references = references


def _catalog_factory(provider_name: str, region: str) -> dict[str, Any]:
    target = regional_provider(provider_name, region)
    factory: dict[str, Any] | None = next((item for item in settings.FACTORY_LLM_INFOS if item["name"] == target), None)
    if factory is None:
        raise LookupError("Provider not found")
    return factory


def catalog_entries(provider_name: str, region: str = "") -> list[tuple[ModelRegistration, dict[str, Any]]]:
    return _catalog_entries(_catalog_factory(provider_name, region))


def _catalog_entries(factory: dict[str, Any]) -> list[tuple[ModelRegistration, dict[str, Any]]]:
    result = []
    for item in factory.get("llm", []):
        raw_types = item.get("mdl_type", item.get("model_type"))
        capabilities = list(raw_types) if isinstance(raw_types, list) else [raw_types]
        capabilities = [canonical_model_type(value) if isinstance(value, str) else value for value in capabilities]
        if {"IMAGE2TEXT", "VISION"} & {tag.strip().upper() for tag in item.get("tags", "").split(",")} and "image2text" not in capabilities:
            capabilities.append("image2text")
        features = item.get("features")
        if features is not None and (not isinstance(features, list) or any(value not in {"is_tools", "thinking"} for value in features)):
            raise ValueError("Invalid provider catalog features")
        is_tools = "is_tools" in features if features is not None else item.get("is_tools", False)
        result.append((ModelRegistration(model_name=item["llm_name"], model_types=capabilities, max_tokens=item.get("max_tokens", 8192), is_tools=is_tools), item))
    return result


def catalog(provider_name: str, region: str = "") -> list[ModelRegistration]:
    merged: dict[str, ModelRegistration] = {}
    for model, _raw in catalog_entries(provider_name, region):
        previous = merged.get(model.model_name)
        if previous is not None:
            model.model_types = list(dict.fromkeys(previous.model_types + model.model_types))
            model.is_tools = previous.is_tools or model.is_tools
            model.max_tokens = max(previous.max_tokens, model.max_tokens)
        merged[model.model_name] = model
    return sorted(merged.values(), key=lambda model: model.model_name)


def public_catalog(provider_name: str, region: str = "") -> list[CatalogPreset]:
    if provider_name not in {factory["name"] for factory in public_factories()}:
        raise LookupError("Provider not found")
    limits = {entry.model_name: raw["max_completion_tokens"] for entry, raw in catalog_entries(provider_name, region) if "max_completion_tokens" in raw}
    return [CatalogPreset(**entry.model_dump(), max_output=limits.get(entry.model_name)) for entry in catalog(provider_name, region)]


def supported_capabilities(provider_name: str) -> set[str]:
    """Expose provider capabilities even when model declarations are supplied by users."""
    capabilities: set[str] = {capability for model in catalog(provider_name) for capability in model.model_types}
    if provider_name == "New API":
        from core.llm.new_api import CAPABILITIES

        capabilities.update(CAPABILITIES)
    if provider_name == "FunASR":
        capabilities.add("speech2text")
    if provider_name in {"RAGcon", "OpenAI-API-Compatible"}:
        capabilities.update({"chat", "image2text", "embedding", "rerank", "speech2text", "tts"})
    if provider_name in {"MinerU", "PaddleOCR", "OpenDataLoader", "SoMark"}:
        capabilities.add("ocr")
    return capabilities


def static_discoveries(provider_name: str, region: str) -> dict[str, DiscoveredModel]:
    return _static_discoveries(provider_name, _catalog_factory(provider_name, region))


def _static_discoveries(provider_name: str, factory: dict[str, Any]) -> dict[str, DiscoveredModel]:
    if provider_name not in {item["name"] for item in public_factories()}:
        raise LookupError("Provider not found")
    merged: dict[str, DiscoveredModel] = {}
    for declaration, raw in _catalog_entries(factory):
        features = raw.get("features")
        if features is None:
            features = (["is_tools"] if declaration.is_tools else []) + (["thinking"] if raw.get("thinking") is True else [])
        if not isinstance(features, list) or any(value not in {"is_tools", "thinking"} for value in features):
            raise ValueError("Invalid provider catalog features")
        features = list(dict.fromkeys(features))
        # Explicit feature declarations are authoritative for display and selection.
        item = DiscoveredModel(
            **{**declaration.model_dump(), "is_tools": "is_tools" in features}, features=features, display_name=declaration.model_name, source="static", max_output=raw.get("max_completion_tokens")
        )
        previous = merged.get(item.model_name)
        if previous is not None:
            item.model_types = list(dict.fromkeys(previous.model_types + item.model_types))
            item.features = list(dict.fromkeys(previous.features + item.features))
            item.is_tools = "is_tools" in item.features
            item.max_tokens = max(previous.max_tokens, item.max_tokens)
            if item.max_output is None:
                item.max_output = previous.max_output
        merged[item.model_name] = item
    if provider_name == "MinerU" and not merged:
        # MinerU's active adapter uses /file_parse, not an OpenAI model inventory.
        merged["MinerU"] = DiscoveredModel(model_name="MinerU", model_types=["ocr"], max_tokens=0, features=[], display_name="MinerU", source="static")
    return merged


async def discover_models(provider_name: str, request: DiscoveryInput, *, preserve_presets: bool = False) -> list[DiscoveredModel]:
    """Discover declarations only; no SQL, registration, inference or credential cache."""
    if provider_name in {"OpenAI-API-Compatible", "HuggingFace", "Jina"} and request.region not in {"", "default"}:
        raise ValueError("Unsupported compatible endpoint region")
    factory = _catalog_factory(provider_name, request.region)
    merged = _static_discoveries(provider_name, factory)
    from core.llm import ModelMeta

    adapter = ModelMeta.get(provider_name)
    if adapter is not None:
        if provider_name == "HuggingFace" and not request.base_url:
            raise ValueError("Supply a HuggingFace inference endpoint")
        base = request.base_url or factory.get("url", "")
        if provider_name == "Tongyi-Qianwen":
            _, base, _ = provider_transport(provider_name, request.api_key, request.base_url, request.region)
        remote = await adapter(request.api_key, base).get_model_list()
        # A local inference server exposes only the models it actually deployed.
        # Keep suggestions in the preset view, out of the live inventory.
        if provider_name in {"FunASR", "HuggingFace"}:
            merged.clear()
        live_ids = provider_name in {"Gemini", "NVIDIA", "Jina", "Tongyi-Qianwen"}
        if live_ids:
            # Presets describe capabilities but do not grant access to a model.
            # The live ID set is authoritative even for saved connections.
            merged = {item.name: merged[item.name] for item in remote if item.name in merged}
        for metadata in remote:
            if provider_name == "Gemini":
                preset = merged.pop(metadata.name, None)
                if preset is not None:
                    supported = [
                        kind
                        for kind in preset.model_types
                        if kind in {"chat", "image2text", "embedding"} and (not metadata.model_types or ("chat" if kind == "image2text" else kind) in metadata.model_types)
                    ]
                    if supported:
                        merged[metadata.name] = preset.model_copy(update={"model_types": supported, "source": "remote", "display_name": metadata.display_name})
                    continue
                if not metadata.model_types:
                    continue
            item = DiscoveredModel(
                model_name=metadata.name,
                model_types=metadata.model_types,
                max_tokens=metadata.max_tokens,
                max_output=metadata.max_output,
                is_tools="is_tools" in metadata.features,
                features=metadata.features,
                display_name=metadata.display_name or metadata.name,
                source="remote",
            )
            # A saved connection can expose only IDs with inferred types and default
            # limits. Preserve curated registrations on a match. The original
            # new-connection discovery contract still prefers the live declaration.
            if provider_name == "aimlapi.com" and (preset := merged.get(item.model_name)):
                # Live endpoint rows carry modalities but omit the tool declaration.
                item.model_types = list(dict.fromkeys([*item.model_types, *preset.model_types]))
                item.features = list(dict.fromkeys([*item.features, *preset.features]))
                item.is_tools = "is_tools" in item.features
                item.max_tokens = max(item.max_tokens, preset.max_tokens)
            elif live_ids and (preset := merged.get(item.model_name)):
                item = preset.model_copy(update={"source": "remote"})
            elif preserve_presets and item.model_name in merged:
                continue
            merged[item.model_name] = item
    return sorted(merged.values(), key=lambda item: item.model_name)


# Only these non-credential settings may leave the owner-scoped instance API.
# Project IDs, account IDs and paired secrets are private even in the editor.
_INSTANCE_FIELDS = {
    "MiniMax": ("group_id",),
    "Azure-OpenAI": ("api_version",),
    "OpenRouter": ("provider_order",),
    "Fish Audio": ("fish_audio_refid",),
    "XunFei Spark": ("spark_app_id",),
    "MinerU": ("mineru_apiserver", "mineru_output_dir", "mineru_backend", "mineru_server_url"),
    "PaddleOCR": ("paddleocr_base_url", "paddleocr_api_url", "paddleocr_algorithm"),
    "OpenDataLoader": ("opendataloader_apiserver", "opendataloader_timeout"),
}
_PRIVATE_INDICATORS = {
    "Google Cloud": ("google_project_id", "has_project"),
    "Tencent Cloud": ("TencentCloud_sid", "has_secret_id"),
    "BaiduYiyan": ("yiyan_ak", "has_access_id"),
    "XunFei Spark": ("spark_api_key", "has_speech_credentials"),
    "PaddleOCR": ("paddleocr_access_token", "has_token"),
    "OpenDataLoader": ("opendataloader_api_key", "has_token"),
}


def _instance_settings(provider: str, credential: str) -> dict[str, str | bool]:
    if provider not in _INSTANCE_FIELDS and provider not in _PRIVATE_INDICATORS:
        return {}
    try:
        envelope = json.loads(credential)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(envelope, dict):
        return {}
    values = envelope["api_key"] if isinstance(envelope.get("api_key"), dict) else envelope
    result: dict[str, str | bool] = {}
    for field in _INSTANCE_FIELDS.get(provider, ()):
        value = values.get(field, values.get(field.upper()))
        if field == "provider_order" and isinstance(value, list) and all(isinstance(item, str) for item in value):
            value = ",".join(value)
        if field == "opendataloader_timeout" and type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not value.strip() or len(value) > 2048 or any(ord(c) < 32 for c in value):
            continue
        if field.endswith(("_url", "_apiserver")):
            try:
                url = urlsplit(value)
                if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.query or url.fragment or "\\" in value:
                    continue
            except ValueError:
                continue
        result[field] = value.strip()
    if provider == "MinerU":
        delete = values.get("mineru_delete_output")
        if isinstance(delete, (str, int)) and str(delete).lower() in {"true", "false", "0", "1"}:
            result["mineru_delete_output"] = str(delete).lower() in {"true", "1"}
    if provider in _PRIVATE_INDICATORS:
        secret, indicator = _PRIVATE_INDICATORS[provider]
        private = values.get(secret, values.get(secret.upper()))
        if isinstance(private, str) and private.strip():
            result[indicator] = True
    return result


def instance_projection(instance: TenantModelInstance, provider: TenantModelProvider) -> dict[str, Any]:
    label = catalog_label(provider.provider_name)
    fields = _instance_settings(label, instance.api_key)
    return {
        **({"provider_settings": fields} if fields else {}),
        "id": instance.id,
        "provider_id": provider.id,
        "provider_name": provider.provider_name,
        "instance_name": instance.instance_name,
        "has_api_key": bool(instance.api_key),
        "supports_balance": supports_balance(label),
        "base_url": instance.base_url,
        "region": provider_transport(label, instance.api_key, instance.base_url, instance.region, stored=True)[2] if instance.api_key or instance.base_url or instance.region else "",
        "status": instance.status,
    }


class InvalidModelCapabilities(ValueError):
    """Reject unknown persisted bits instead of displaying a partial declaration."""


def model_projection(model: TenantModel, instance: TenantModelInstance, provider: TenantModelProvider) -> dict[str, Any]:
    capabilities = model.model_types
    if sum(MODEL_TYPE_BITS[name] for name in capabilities) != model.model_type:
        raise InvalidModelCapabilities("Unsupported stored model capabilities")
    active = bool(capabilities) and model.status == "active" and instance.status == "active" and provider.status == "active"
    return {
        "id": model.id,
        "name": model.model_name,
        "provider_id": provider.id,
        "provider_name": provider.provider_name,
        "instance_id": instance.id,
        "instance_name": instance.instance_name,
        "model_types": capabilities,
        "status": model.status,
        "effective_status": "active" if active else "inactive",
        "max_tokens": model.max_tokens,
        "is_tools": model.is_tools,
        "reference": model.id,
        "extra": public_model_extra(provider.provider_name, instance.api_key, model.extra or {}),
    }


async def lock_owner(db: AsyncSession, tenant_id: str) -> Tenant:
    owner = await db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update())
    if owner is None:
        raise LookupError("Tenant not found")
    return owner


def catalog_label(selector: str) -> str:
    """Keep the factory's spelling when a catalog label has a unique match."""
    selector = selector.strip()
    matches = {item["name"] for item in public_factories() if item["name"].lower() == selector.lower()}
    return str(next(iter(matches))) if len(matches) == 1 else selector


async def _find_provider(db: AsyncSession, tenant_id: str, selector: str) -> TenantModelProvider | None:
    """Resolve owned ID, exact name, then an unambiguous case-insensitive name."""
    selector = selector.strip()
    owned = TenantModelProvider.tenant_id == tenant_id
    folded = func.lower(TenantModelProvider.provider_name) == selector.lower()
    variants = select(func.count(TenantModelProvider.id)).where(owned, folded).correlate(None).scalar_subquery()
    query = (
        select(TenantModelProvider)
        .where(owned, or_(TenantModelProvider.id == selector, TenantModelProvider.provider_name == selector, folded & (variants == 1)))
        .order_by((TenantModelProvider.id == selector).desc())
        .limit(1)
    )
    return await db.scalar(query)


async def catalog_provider_name(db: AsyncSession, tenant_id: str, selector: str) -> str:
    """A public factory can be browsed before it has a tenant registration."""
    provider = await _find_provider(db, tenant_id, selector)
    return catalog_label(provider.provider_name if provider is not None else selector)


async def provider_for_owner(db: AsyncSession, tenant_id: str, name: str) -> TenantModelProvider:
    provider = await _find_provider(db, tenant_id, name)
    if provider is None:
        raise LookupError("Provider not found")
    return provider


async def instance_for_owner(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str) -> tuple[TenantModelProvider, TenantModelInstance]:
    provider = await provider_for_owner(db, tenant_id, provider_name)
    query = (
        select(TenantModelInstance)
        .where(TenantModelInstance.provider_id == provider.id, or_(TenantModelInstance.instance_name == instance_name, TenantModelInstance.id == instance_name))
        .order_by((TenantModelInstance.id == instance_name).desc())
        .limit(1)
    )
    instance = await db.scalar(query)
    if instance is None:
        raise LookupError("Instance not found")
    return provider, instance


async def add_provider(db: AsyncSession, tenant_id: str, name: str) -> dict[str, Any]:
    await lock_owner(db, tenant_id)
    name = catalog_label(name)
    if name not in {item["name"] for item in public_factories()}:
        raise LookupError("Provider not found")
    catalog(name)
    existing = (await db.scalars(select(TenantModelProvider).where(TenantModelProvider.tenant_id == tenant_id, func.lower(TenantModelProvider.provider_name) == name.lower()).limit(2))).all()
    if len(existing) > 1:
        raise ModelConflict("Ambiguous provider name")
    if existing:
        provider = existing[0]
        return {"id": provider.id, "name": name, "status": provider.status}
    provider = TenantModelProvider(id=uuid4().hex, tenant_id=tenant_id, provider_name=name, status="active")
    db.add(provider)
    await db.flush()
    return {"id": provider.id, "name": name, "status": provider.status}


def validate_video_model(provider: str, name: str, capabilities: Sequence[str]) -> None:
    """Only the supported video IDs have job adapters. Never probe or route them as chat."""
    if provider == "Mistral" and "speech2text" in capabilities and "realtime" in name.lower():
        raise ValueError("A Mistral file transcription model is required")
    if provider == "FunASR" and list(capabilities) != ["speech2text"]:
        raise ValueError("FunASR only supports speech transcription")
    if provider == "New API":
        from core.llm.new_api import CAPABILITIES, wire_name

        wire_name(name)
        if not set(capabilities) <= CAPABILITIES:
            raise ValueError("Unsupported New API model capability")
    supported = name in VIDEO_MODELS.get(provider, ())
    if provider == "Kling" and not supported:
        from common.kling import IMAGE_MODEL

        if name != IMAGE_MODEL or list(capabilities) != ["image_generation"]:
            raise ValueError("Select a supported Kling image or video model with its declared capability")
    if supported and list(capabilities) != ["video_generation"]:
        raise ValueError("Select only video generation for this video model")
    if not supported and "video_generation" in capabilities:
        raise ValueError("Unsupported video model for this provider")


async def add_model(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str, registration: ModelRegistration | AddModelInput, *, verified: bool | None = None) -> dict[str, Any]:
    await lock_owner(db, tenant_id)
    provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
    if isinstance(registration, AddModelInput) and not registration.model_types:
        mask = _catalog_mask(provider.provider_name, instance.region, registration.model_name)
        if mask:
            registration = registration.model_copy(update={"model_types": [name for name, bit in MODEL_TYPE_BITS.items() if mask & bit]})
        elif registration.is_tools or registration.extra.get("thinking"):
            raise ValueError("Model options require a known capability")
    validate_video_model(provider.provider_name, registration.model_name, registration.model_types)
    validate_options(provider.provider_name, registration.model_types, {**registration.extra, "is_tools": registration.is_tools})
    if await db.scalar(select(TenantModel.id).where(TenantModel.instance_id == instance.id, TenantModel.model_name == registration.model_name)):
        raise ModelConflict("Model already exists")
    model = registered_model(provider, instance, registration, verified=verified)
    db.add(model)
    await db.flush()
    return model_projection(model, instance, provider)


def registered_model(
    provider: TenantModelProvider, instance: TenantModelInstance, registration: ModelRegistration | AddModelInput, *, extra: dict[str, bool | int] | None = None, verified: bool | None = None
) -> TenantModel:
    return TenantModel(
        provider_id=provider.id,
        instance_id=instance.id,
        model_name=registration.model_name,
        model_type=sum(MODEL_TYPE_BITS[capability] for capability in registration.model_types),
        status="active",
        extra={
            **registration.extra,
            **(extra or {}),
            **({"verify": "success" if verified else "fail"} if verified is not None else {}),
            "max_tokens": registration.max_tokens,
            "is_tools": registration.is_tools,
        },
    )


async def update_instance_models(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str, request: InstanceModelTypesInput) -> None:
    """Replace the effective capabilities of each named model in one transaction."""
    await lock_owner(db, tenant_id)
    provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
    for name in request.model_name:
        validate_video_model(provider.provider_name, name, request.model_type)
    rows = await db.scalars(select(TenantModel).where(TenantModel.provider_id == provider.id, TenantModel.instance_id == instance.id, TenantModel.model_name.in_(request.model_name)))
    registered = {model.model_name: model for model in rows}
    missing = set(request.model_name) - registered.keys()
    declarations = {}
    if missing:
        label = catalog_label(provider.provider_name)
        region = provider_transport(label, instance.api_key, instance.base_url, instance.region, stored=True)[2]
        declarations = {model.model_name: model for model in catalog(label, region) if model.model_name in missing}
        if missing - declarations.keys():
            raise LookupError("Model not found")

    mask = sum(MODEL_TYPE_BITS[capability] for capability in request.model_type)
    for name in request.model_name:
        if name in registered:
            if registered[name].model_type != mask:
                if "verify" in registered[name].extra:
                    registered[name].extra = {**registered[name].extra, "verify": "unknown"}
                registered[name].model_type = mask
        else:
            declaration = declarations[name]
            db.add(
                TenantModel(
                    provider_id=provider.id,
                    instance_id=instance.id,
                    model_name=name,
                    model_type=mask,
                    status="active",
                    extra={"max_tokens": declaration.max_tokens, "is_tools": declaration.is_tools},
                )
            )
    await db.flush()


def validate_key(provider_name: str, api_key: str) -> None:
    # Local servers and parser adapters may carry empty credentials. All other
    # structured provider envelopes are retained verbatim, without key echo.
    optional = {"FunASR", "Ollama", "VLLM", "LocalAI", "LM-Studio", "Xinference", "ModelScope", "Builtin", "MinerU", "PaddleOCR", "OpenDataLoader", "SoMark"}
    if not api_key.strip() and provider_name not in optional:
        raise ValueError("API key is required for this provider")
    if provider_name == "Mistral":
        from core.llm.mistral_auth import mistral_credentials

        mistral_credentials(api_key)
    if api_key and api_key != api_key.strip():
        raise ValueError("API key must not have surrounding whitespace")


def candidate_models(provider_name: str, request: ConnectionCandidate) -> list[ModelRegistration]:
    if provider_name not in {item["name"] for item in public_factories()}:
        raise LookupError("Provider not found")
    validate_key(provider_name, request.api_key)
    provider_transport(provider_name, request.api_key, request.base_url, request.region)
    if provider_name == "SoMark":
        validate_somark_connection(request.base_url, request.api_key)
    if isinstance(request, InstanceInput) and request.model_info is not None:
        for entry in request.model_info:
            validate_video_model(provider_name, entry.model_name, entry.model_type)
            validate_options(provider_name, entry.model_type, entry.extra)
        return [entry.registration() for entry in request.model_info]
    models = catalog(provider_name, request.region)
    if request.model_ids is not None:
        available = {model.model_name for model in models}
        if not set(request.model_ids) <= available:
            raise ValueError("Selected model is not in the provider catalog")
        models = [model for model in models if model.model_name in request.model_ids]
    custom = [request.custom_model] if request.custom_model is not None else request.custom_models
    if custom:
        selected = {model.model_name for model in models}
        if any(model.model_name in selected for model in custom):
            raise ValueError("Custom model duplicates a selected catalog model")
        models = [*custom, *models]
    # A generic endpoint can be registered first and receive models later.
    # Only an implicit verification can consult the remote inventory.
    if not models and request.model_ids is not None:
        raise ValueError("Select a catalog model or supply a custom model for verification")
    # Validate the entire candidate before any selected model can incur a charge.
    for model in models:
        validate_video_model(provider_name, model.model_name, model.model_types)
        validate_options(provider_name, model.model_types, {**model.extra, "is_tools": model.is_tools})
    return models


async def require_available_instance_name(db: AsyncSession, provider_id: str, name: str, *, exclude_id: str | None = None) -> None:
    # Both names and IDs are accepted in paths. A name must not shadow a sibling ID.
    conflict = select(TenantModelInstance.id).where(
        TenantModelInstance.provider_id == provider_id,
        or_(TenantModelInstance.instance_name == name, TenantModelInstance.id == name),
    )
    if exclude_id is not None:
        conflict = conflict.where(TenantModelInstance.id != exclude_id)
    if await db.scalar(conflict):
        raise ModelConflict("Instance already exists")


async def check_connection_only(db: AsyncSession, tenant_id: str, provider_name: str, *, candidate: ConnectionCandidate | None = None, instance_name: str | None = None) -> None:
    """The CLI checks connectivity without inference, registration, or verification receipts."""
    from core.llm import ModelMeta

    if db.new or db.dirty or db.deleted:
        raise ValueError("Connection verification requires a clean transaction")
    if (candidate is None) == (instance_name is None):
        raise ValueError("Supply either an instance or a draft connection")
    if candidate is not None:
        if candidate.model_fields_set.intersection({"model_ids", "custom_model", "custom_models"}):
            raise ValueError("A connection-only check cannot select models")
        provider = await _find_provider(db, tenant_id, provider_name)
        name = catalog_label(provider.provider_name if provider is not None else provider_name)
        key, base, region = candidate.api_key, candidate.base_url, candidate.region
    else:
        provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name or "")
        if instance.status != "active":
            raise ValueError("Instance is inactive")
        name = catalog_label(provider.provider_name)
        key, base, region = instance.api_key, instance.base_url, instance.region
    owner = await db.get(Tenant, tenant_id)
    if owner is None or owner.status != "1":
        raise LookupError("Tenant not found")
    if provider is not None and provider.status != "active":
        raise ValueError("Provider is inactive")
    factory = _catalog_factory(name, region)
    if name not in {item["name"] for item in public_factories()}:
        raise LookupError("Provider not found")
    adapter = ModelMeta.get(name)
    if adapter is None:
        raise NotImplementedError
    validate_key(name, key)
    await db.rollback()
    # Never count bundled catalog entries as proof of a working connection.
    try:
        async with asyncio.timeout(30):
            await adapter(key, base or factory.get("url", "")).get_model_list()
    except NotImplementedError:
        raise
    except Exception:
        raise ValueError("Provider connection failed") from None


async def verify_candidate(db: AsyncSession, tenant_id: str, provider_name: str, request: ConnectionCandidate) -> dict[str, Any]:
    if db.new or db.dirty or db.deleted:
        raise ValueError("Connection verification requires a clean transaction")
    provider = await _find_provider(db, tenant_id, provider_name)
    name = catalog_label(provider.provider_name if provider is not None else provider_name)
    models = candidate_models(name, request)
    return await _verify_registration(db, tenant_id, provider, name, request, models)


async def _verify_registration(
    db: AsyncSession,
    tenant_id: str,
    provider: TenantModelProvider | None,
    provider_name: str,
    request: ConnectionCandidate,
    models: list[ModelRegistration],
) -> dict[str, Any]:
    from api.db.services.provider_verification import remote_probe_model, verify_models

    # An implicit catalog may contain many costly models. Keep the configured
    # single-model probe unless the caller explicitly selected a set.
    selected = models
    if request.model_ids is None and not (isinstance(request, InstanceInput) and request.model_info):
        custom = [request.custom_model] if request.custom_model is not None else request.custom_models
        if custom:
            selected = custom
        else:
            target = regional_provider(provider_name, request.region)
            factory = next(item for item in settings.FACTORY_LLM_INFOS if item["name"] == target)
            preferred = factory.get("default_probe_model")
            selected = models[:1] if preferred is None else [model for model in models if model.model_name == preferred]
            if preferred is not None and not selected:
                raise ValueError("Default verification model is not in the provider catalog")
    owner = await db.get(Tenant, tenant_id)
    if owner is None or owner.status != "1":
        raise LookupError("Tenant not found")
    if provider is not None and provider.status != "active":
        raise ValueError("Provider is inactive")
    if provider is not None and isinstance(request, InstanceInput):
        await require_available_instance_name(db, provider.id, request.instance_name)
    # Read-only checks have taken no row locks. Release their transaction before
    # external I/O; creation rechecks owner/status/uniqueness under its write lock.
    await db.rollback()
    key, base, _region = provider_transport(provider_name, request.api_key, request.base_url, request.region)
    if not selected and not isinstance(request, InstanceInput) and request.model_ids is None:
        base = base or _catalog_factory(provider_name, request.region).get("url", "")
        selected = [await remote_probe_model(provider_name, key, base)]
    return await verify_models(provider_name, key, base, selected)


def _verification_statuses(verification: dict[str, Any]) -> dict[str, bool]:
    if not verification:
        return {}
    return {row["model_name"]: row["verified"] for row in verification.get("results", [verification]) if row.get("attempted", True)}


async def instance_balance(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str) -> dict[str, Any]:
    provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
    owner = await db.get(Tenant, tenant_id)
    if owner is None or owner.status != "1":
        raise LookupError("Tenant not found")
    if provider.status != "active" or instance.status != "active":
        raise ValueError("Inactive instance")
    saved = provider.provider_name, instance.api_key, instance.base_url, instance.region
    await db.rollback()
    return await read_balance(*saved)


class ProviderTaskError(Exception):
    """A provider task or inventory could not be fetched or validated."""


async def _task_access(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str) -> tuple[str, dict[str, str]]:
    from core.llm.model_meta import authorization, endpoint

    provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
    owner = await db.get(Tenant, tenant_id)
    if owner is None or owner.status != "1":
        raise LookupError("Tenant not found")
    if provider.status != "active" or instance.status != "active":
        raise ValueError("Inactive provider instance")
    # The Python factory corresponding to the Go Gitee driver is GiteeAI.
    if provider.provider_name != "GiteeAI":
        raise NotImplementedError
    base = instance.base_url or next((item["url"] for item in public_factories() if item["name"] == provider.provider_name), "")
    endpoint(base)
    headers = authorization(instance.api_key, base)
    if not headers:
        raise ValueError("Missing task credential")
    await db.rollback()
    return base.rstrip("/") + "/tasks", headers


async def _task_response(url: str, headers: dict[str, str]) -> dict[str, Any]:
    from core.llm.model_meta import MAX_BODY_BYTES

    try:
        async with asyncio.timeout(30), httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            async with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    raise ProviderTaskError
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BODY_BYTES:
                        raise ProviderTaskError
        payload = json.loads(body)
    except (httpx.HTTPError, ValueError, RecursionError, TimeoutError):
        raise ProviderTaskError from None
    if not isinstance(payload, dict) or payload.get("error") is not None:
        raise ProviderTaskError
    code = payload.get("code")
    if code is not None and (type(code) is not int or code != 0):
        raise ProviderTaskError
    return payload


async def provider_task(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str, task_id: str) -> dict[str, Any]:
    """Read one owned task and expose only validated, ordered parse segments."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", task_id):
        raise ValueError("Invalid task ID")
    url, headers = await _task_access(db, tenant_id, provider_name, instance_name)
    secret = headers["Authorization"].removeprefix("Bearer ")
    if task_id == secret:
        raise ProviderTaskError
    url += "/" + task_id
    state = await _task_response(url + "/status", headers)
    status = state.get("status")
    if state.get("task_id", task_id) != task_id or status not in ("pending", "queued", "running", "processing", "success"):
        raise ProviderTaskError
    task: dict[str, Any] = {"task_id": task_id, "status": status}
    if status != "success":
        return task
    output = await _task_response(url + "/get", headers)
    segments = output.get("segments")
    if output.get("task_id", task_id) != task_id or not isinstance(segments, list) or not segments:
        raise ProviderTaskError
    parts: dict[int, str] = {}
    for segment in segments:
        if not isinstance(segment, dict):
            raise ProviderTaskError
        index, content = segment.get("index"), segment.get("content")
        if type(index) is not int or not 0 <= index <= 2**53 - 1 or index in parts or not isinstance(content, str) or not content.strip() or secret in content:
            raise ProviderTaskError
        parts[index] = content
    task["segments"] = [{"index": i, "content": parts[i]} for i in sorted(parts)]
    return task


async def list_provider_tasks(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str) -> list[dict[str, str]]:
    """Read the selected owner's task summaries without exposing raw supplier data."""
    url, headers = await _task_access(db, tenant_id, provider_name, instance_name)
    payload = await _task_response(url, headers)
    if not isinstance(payload.get("items"), list):
        raise ProviderTaskError
    tasks = []
    seen = set()
    for item in payload["items"]:
        if not isinstance(item, dict):
            raise ProviderTaskError
        task_id, status = item.get("task_id"), item.get("status")
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", task_id) or task_id in seen or task_id == headers["Authorization"].removeprefix("Bearer "):
            raise ProviderTaskError
        if status not in ("pending", "queued", "running", "processing", "success", "failed", "cancelled"):
            raise ProviderTaskError
        seen.add(task_id)
        tasks.append({"task_id": task_id, "status": status})
    return tasks


async def verify_instance(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str, model_id: str | None = None) -> dict[str, Any]:
    """Probe one enabled model with the saved endpoint and credential only."""
    from api.db.services.provider_verification import verify_model

    if db.new or db.dirty or db.deleted:
        raise ValueError("Connection verification requires a clean transaction")
    provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
    owner = await db.get(Tenant, tenant_id)
    if owner is None or owner.status != "1":
        raise LookupError("Tenant not found")
    if provider.status != "active" or instance.status != "active":
        raise ValueError("Provider or instance is inactive")
    query = select(TenantModel).where(TenantModel.instance_id == instance.id, TenantModel.provider_id == provider.id, TenantModel.status == "active")
    if model_id is not None:
        query = query.where(TenantModel.id == model_id)
    else:
        query = query.where(TenantModel.model_type != 0)
    model = await db.scalar(query.order_by(TenantModel.registration_order).limit(1))
    if model is None and model_id is not None:
        raise LookupError("Model not found")
    if model is None or not model.model_types:
        raise ValueError("No active model to verify")
    validate_video_model(provider.provider_name, model.model_name, model.model_types)
    name = provider.provider_name
    saved_options = somark_options(instance.api_key, model.extra) if name == "SoMark" else {}
    probe = ModelRegistration(model_name=model.model_name, model_types=model.model_types, max_tokens=model.max_tokens, is_tools=model.is_tools, extra=saved_options)
    key, base, _region = provider_transport(name, instance.api_key, instance.base_url, instance.region, stored=True)
    # Bind the receipt to the exact tenant, instance credential and capability.
    # Release the read transaction before potentially slow provider I/O.
    receipt = (
        select(TenantModel)
        .join(TenantModelInstance, TenantModel.instance_id == TenantModelInstance.id)
        .join(TenantModelProvider, TenantModelInstance.provider_id == TenantModelProvider.id)
        .join(Tenant, TenantModelProvider.tenant_id == Tenant.id)
        .where(
            Tenant.id == tenant_id,
            Tenant.status == "1",
            TenantModelProvider.id == provider.id,
            TenantModelProvider.status == "active",
            TenantModelInstance.id == instance.id,
            TenantModelInstance.status == "active",
            TenantModelInstance.api_key == instance.api_key,
            TenantModelInstance.region == instance.region,
            TenantModelInstance.base_url == instance.base_url,
            TenantModel.id == model.id,
            TenantModel.status == "active",
            TenantModel.provider_id == provider.id,
            TenantModel.model_type == model.model_type,
            TenantModel.model_name == model.model_name,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    await db.rollback()
    error = None
    try:
        result = await verify_model(name, key, base, probe)
    except ValueError as exc:
        result = {}
        error = str(exc)
    current = await db.scalar(receipt)
    if current is None or (name == "SoMark" and somark_options(key, current.extra) != saved_options):
        raise ModelConflict("Model configuration changed during verification")
    current.extra = {**current.extra, "verify": "fail" if error is not None else "success"}
    await db.flush()
    if error is not None:
        raise ModelProbeFailure(error)
    return result


async def create_instance(db: AsyncSession, tenant_id: str, provider_name: str, request: InstanceInput) -> dict[str, Any]:
    if db.new or db.dirty or db.deleted:
        raise ValueError("Connection verification requires a clean transaction")
    selector = provider_name
    existing = await _find_provider(db, tenant_id, selector)
    existing_id = existing.id if existing is not None else None
    stored_name = existing.provider_name if existing is not None else None
    provider_name = catalog_label(stored_name if stored_name is not None else selector)
    draft = request.model_fields_set == {"instance_name"}
    if draft and provider_name not in {item["name"] for item in public_factories()}:
        raise LookupError("Provider not found")
    models = [] if draft else candidate_models(provider_name, request)
    verification: dict[str, Any] = {}
    if models:
        verification = await _verify_registration(db, tenant_id, existing, provider_name, request, models)
    owner = await lock_owner(db, tenant_id)
    if owner.status != "1":
        raise LookupError("Tenant not found")
    # Verification releases the read transaction. Never attach the verified
    # credential to a replacement registration or re-create a deleted ID.
    provider = await _find_provider(db, tenant_id, selector)
    if existing_id is not None and (provider is None or provider.id != existing_id):
        raise ModelConflict("Provider changed during verification")
    if provider is not None and provider.provider_name != (stored_name if stored_name is not None else provider_name):
        raise ModelConflict("Provider changed during verification")
    if provider is None:
        if await db.scalar(select(TenantModelProvider.id).where(TenantModelProvider.tenant_id == tenant_id, func.lower(TenantModelProvider.provider_name) == provider_name.lower())):
            raise ModelConflict("Ambiguous provider name")
        provider = TenantModelProvider(id=uuid4().hex, tenant_id=tenant_id, provider_name=provider_name, status="active")
        db.add(provider)
        await db.flush()
    if provider.status != "active":
        raise ValueError("Provider is inactive")
    await require_available_instance_name(db, provider.id, request.instance_name)
    instance = TenantModelInstance(
        id=uuid4().hex,
        provider_id=provider.id,
        instance_name=request.instance_name,
        api_key=request.api_key,
        base_url=request.base_url,
        region=request.region,
        status="inactive" if draft else "active",
    )
    db.add(instance)
    await db.flush()
    verified = _verification_statuses(verification)
    for model in models:
        await add_model(db, tenant_id, provider.id, instance.id, model, verified=verified.get(model.model_name))
    return instance_projection(instance, provider)


async def _replace_model_inventory(
    db: AsyncSession, tenant_id: str, provider: TenantModelProvider, instance: TenantModelInstance, entries: list[InstanceModelInput], verified: dict[str, bool]
) -> None:
    rows = await db.scalars(select(TenantModel).where(TenantModel.provider_id == provider.id, TenantModel.instance_id == instance.id).order_by(TenantModel.id).with_for_update())
    existing = {model.model_name: model for model in rows}
    for entry in entries:
        model = existing.pop(entry.model_name, None)
        if model is None:
            await add_model(db, tenant_id, provider.id, instance.id, entry.registration(), verified=verified.get(entry.model_name))
            continue
        mask = sum(MODEL_TYPE_BITS[kind] for kind in entry.model_type)
        if model.model_type & ~mask:
            await require_unreferenced(db, [(model, instance, provider)])
        if mask != model.model_type or (provider.provider_name == "SoMark" and any(model.extra.get(k) != v for k, v in entry.extra.items())):
            model.model_type = mask
            model.extra = {**model.extra, "verify": "unknown"}
        model.extra = {**model.extra, **entry.extra, "max_tokens": entry.max_tokens}
        if entry.model_name in verified:
            model.extra = {**model.extra, "verify": "success" if verified[entry.model_name] else "fail"}
    await delete_models(db, [(model, instance, provider) for model in existing.values()])


def _instance_credential(provider: str, instance: TenantModelInstance, patch: InstancePatch) -> str:
    if provider == "Mistral OCR" and patch.api_key:
        return _rotate_mistral_ocr_key(instance, patch)
    if provider == "SoMark" and (patch.api_key or patch.clear_api_key or patch.base_url is not None or patch.model_info or patch.status == "active"):
        endpoint = instance.base_url if patch.base_url is None else patch.base_url
        key = "" if patch.clear_api_key else patch.api_key or instance.api_key
        validate_somark_connection(endpoint, key, stored=not bool(patch.api_key))
        if instance.api_key and not patch.clear_api_key and not patch.api_key and endpoint.rstrip("/") != instance.base_url.rstrip("/"):
            raise ValueError("Enter a new SoMark API key for a different endpoint")
        return key
    if provider not in {"Mistral", "StepFun", "HuggingFace"} or patch.clear_api_key:
        return patch.api_key or instance.api_key

    same_endpoint = (patch.base_url is None or patch.base_url.rstrip("/") == (instance.base_url or "").rstrip("/")) and patch.region in (None, instance.region)
    if not patch.api_key:
        if instance.api_key and not same_endpoint:
            raise ValueError(f"Enter a new {provider} API key for a different endpoint")
        return instance.api_key
    if provider != "Mistral":
        return patch.api_key

    from core.llm.mistral_auth import mistral_credentials

    token, voice = mistral_credentials(patch.api_key)
    if not voice and same_endpoint and instance.api_key:
        try:
            _, voice = mistral_credentials(instance.api_key)
        except ValueError:
            # A valid replacement must still repair an invalid legacy envelope.
            voice = None
    return json.dumps({"api_key": token, "voice_id": voice}, separators=(",", ":")) if voice else token


def _rotate_mistral_ocr_key(instance: TenantModelInstance, patch: InstancePatch) -> str:
    """Retain only PDF options and an unchanged endpoint when the token rotates."""

    def decode(raw: str) -> dict[str, Any]:
        if not raw.lstrip().startswith(("{", "[")):
            return {"api_key": raw}
        try:
            fields = json.loads(raw)
        except ValueError:
            raise ValueError("Invalid Mistral OCR credential") from None
        if not isinstance(fields, dict):
            raise ValueError("Invalid Mistral OCR credential")
        nested = fields.get("api_key")
        if isinstance(nested, dict):
            fields.pop("api_key")
            fields.update(nested)
        return fields

    if not patch.api_key:
        return instance.api_key
    current = decode(patch.api_key)
    token = current.get("api_key", current.get("mistral_ocr_api_key", current.get("MISTRAL_OCR_API_KEY")))
    if not isinstance(token, str) or not token or token != token.strip():
        raise ValueError("Invalid Mistral OCR credential")
    try:
        previous = decode(instance.api_key)
    except ValueError:
        # The replacement must also work when a legacy envelope is malformed.
        previous = {}
    updated: dict[str, Any] = {"api_key": token}
    for name in ("mistral_ocr_keep_header_footer", "mistral_ocr_table_format", "mistral_ocr_base_url"):
        for options in (current, previous):
            if name in options or name.upper() in options:
                updated[name] = options.get(name, options.get(name.upper()))
                break
            if name == "mistral_ocr_base_url" and patch.base_url not in (None, instance.base_url):
                break
    return token if len(updated) == 1 else json.dumps(updated, separators=(",", ":"))


async def _parser_inventory(db: AsyncSession, instance: TenantModelInstance) -> dict[str, tuple[str, dict[str, bool | str]]]:
    """Recheck model identities and effective settings after releasing the probe transaction."""
    rows = await db.execute(select(TenantModel.model_name, TenantModel.id, TenantModel.extra).where(TenantModel.instance_id == instance.id))
    return {name: (model_id, somark_options(instance.api_key, extra)) for name, model_id, extra in rows}


async def patch_instance(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str, request: InstancePatch) -> dict[str, Any]:
    verified: dict[str, bool] = {}
    snapshot = None
    saved_settings: dict[str, tuple[str, dict[str, bool | str]]] | None = None
    if request.model_info:
        provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
        for item in request.model_info:
            validate_video_model(provider.provider_name, item.model_name, item.model_type)
            validate_options(provider.provider_name, item.model_type, item.extra)
        if request.verify:
            from api.db.services.provider_verification import verify_models

            if request.clear_api_key or (request.base_url is not None and request.base_url != instance.base_url and not request.api_key and instance.api_key):
                raise ValueError("Supply credentials to verify a changed endpoint")
            snapshot = (provider.id, instance.id, instance.api_key, instance.base_url, instance.region, instance.status, provider.status)
            name = provider.provider_name
            key, base, _ = provider_transport(
                name,
                _instance_credential(name, instance, request),
                request.base_url if request.base_url is not None else instance.base_url,
                request.region if request.region is not None else instance.region,
                stored=not bool(request.api_key),
            )
            probes = [item.registration() for item in request.model_info]
            if name == "SoMark":
                saved_settings = await _parser_inventory(db, instance)
                for probe in probes:
                    defaults = saved_settings.get(probe.model_name, ("", {}))[1]
                    probe.extra = {**defaults, **probe.extra}
            if db.new or db.dirty or db.deleted:
                raise ValueError("Connection verification requires a clean transaction")
            await db.rollback()
            result = await verify_models(name, key, base, probes)
            verified = _verification_statuses(result)
            if not any(verified.get(model.model_name) for model in probes):
                raise ValueError("Model verification failed")
    await lock_owner(db, tenant_id)
    provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
    if snapshot is not None and snapshot != (provider.id, instance.id, instance.api_key, instance.base_url, instance.region, instance.status, provider.status):
        raise ModelConflict("Instance changed during verification")
    if saved_settings is not None and saved_settings != await _parser_inventory(db, instance):
        raise ModelConflict("Model configuration changed during verification")
    previous = (instance.api_key, instance.base_url, instance.region)
    if request.instance_name is not None and request.instance_name != instance.instance_name:
        await require_available_instance_name(db, provider.id, request.instance_name, exclude_id=instance.id)
    if provider.provider_name == "Google Cloud" and not request.clear_api_key and (request.region is not None or request.api_key):
        from api.db.provider_catalog import google_instance_patch

        # The SDK reads the private envelope. A blank replacement keeps the stored service account.
        key, region = google_instance_patch(instance.api_key, region=request.region, api_key=request.api_key or None)
        request = request.model_copy(update={"api_key": key, "region": region})
    updated_key = _instance_credential(provider.provider_name, instance, request)
    provider_transport(
        provider.provider_name,
        updated_key,
        request.base_url if request.base_url is not None else instance.base_url,
        request.region if request.region is not None else instance.region,
        stored=not bool(request.api_key),
    )
    if request.clear_api_key:
        validate_key(provider.provider_name, "")
        instance.api_key = ""
    elif request.api_key:
        validate_key(provider.provider_name, request.api_key)
        instance.api_key = updated_key
    for field in ("instance_name", "base_url", "region", "status"):
        if field in request.model_fields_set:
            setattr(instance, field, getattr(request, field))
    if instance.status == "active" and not any(previous):
        validate_key(provider.provider_name, instance.api_key)
    if previous != (instance.api_key, instance.base_url, instance.region):
        models = await db.scalars(select(TenantModel).where(TenantModel.instance_id == instance.id).with_for_update())
        for model in models:
            if provider.provider_name == "SoMark" and previous[0] != instance.api_key:
                # Preserve legacy defaults before replacing the connection secret.
                model.extra = {**somark_options(previous[0], {}), **model.extra}
            if "verify" in model.extra:
                model.extra = {**model.extra, "verify": "unknown"}
    await db.flush()
    if request.model_info is not None:
        await _replace_model_inventory(db, tenant_id, provider, instance, request.model_info, verified)
        await db.flush()
    return instance_projection(instance, provider)


async def provider_capabilities_for_owner(db: AsyncSession, tenant_id: str) -> dict[str, set[str]]:
    """Read inventory capability metadata without loading instance credentials."""
    query = (
        select(TenantModelProvider.provider_name, TenantModel.model_type).join(TenantModelProvider, TenantModel.provider_id == TenantModelProvider.id).where(TenantModelProvider.tenant_id == tenant_id)
    )
    capabilities: dict[str, set[str]] = {}
    for name, mask in (await db.execute(query)).all():
        capabilities.setdefault(name, set()).update(capability for capability, bit in MODEL_TYPE_BITS.items() if mask & bit)
    return capabilities


async def inventory_owner_name(db: AsyncSession, user_id: str, owner_id: str) -> str:
    """Joined members can select active models without gaining provider management access."""
    query = select(Tenant.name).where(Tenant.id == owner_id, Tenant.status == StatusEnum.VALID.value)
    if owner_id != user_id:
        query = query.join(UserTenant, UserTenant.tenant_id == Tenant.id).where(
            UserTenant.user_id == user_id,
            UserTenant.status == StatusEnum.VALID.value,
            UserTenant.role.in_([UserTenantRole.OWNER, UserTenantRole.ADMIN, UserTenantRole.NORMAL]),
        )
    owner = (await db.execute(query)).one_or_none()
    if owner is None:
        raise PermissionError("Permission denied")
    return owner[0] or ""


def _catalog_mask(provider: str, region: str, name: str) -> int:
    # Match the historical provider spelling without guessing between two
    # factories or between models whose identifiers differ only by case.
    labels = [item["name"] for item in public_factories() if item["name"].casefold() == provider.strip().casefold()]
    if len(labels) != 1:
        return 0
    try:
        label = regional_provider(labels[0], region)
    except ValueError:
        return 0
    factories = [item for item in settings.FACTORY_LLM_INFOS if item["name"] == label]
    if len(factories) != 1:
        return 0
    entries = [item for item in factories[0].get("llm", []) if item["llm_name"].casefold() == name.casefold()]
    if len(entries) != 1 or entries[0]["llm_name"] != name:
        return 0
    try:
        registration, _ = _catalog_entries({"llm": entries})[0]
    except ValueError:
        # A partial or invalid declaration is not a safe migration.
        return 0
    return sum(MODEL_TYPE_BITS[kind] for kind in registration.model_types)


async def repair_missing_model_types(db: AsyncSession, tenant_id: str, *, instance_id: str | None = None, model_id: str | None = None) -> bool:
    """Repair historical zero masks using only the owning instance's local catalog."""
    query = (
        select(TenantModel, TenantModelProvider.provider_name, TenantModelInstance.region)
        .join(TenantModelInstance, (TenantModel.instance_id == TenantModelInstance.id) & (TenantModel.provider_id == TenantModelInstance.provider_id))
        .join(TenantModelProvider, TenantModel.provider_id == TenantModelProvider.id)
        .where(TenantModelProvider.tenant_id == tenant_id, TenantModel.model_type == 0)
        .order_by(TenantModel.provider_id, TenantModel.instance_id, TenantModel.id)
        .with_for_update(of=TenantModel)
    )
    if instance_id is not None:
        query = query.where(TenantModel.instance_id == instance_id)
    if model_id is not None:
        query = query.where(TenantModel.id == model_id)
    # Row locks recheck the zero predicate after concurrent explicit edits.
    # Do not guess by model name alone or import a different region's mask.
    repaired = False
    catalog_masks: dict[tuple[str, str, str], int] = {}
    for model, provider, region in await db.execute(query):
        key = (provider, region, model.model_name)
        if key not in catalog_masks:
            catalog_masks[key] = _catalog_mask(*key)
        if catalog_masks[key]:
            model.model_type = catalog_masks[key]
            repaired = True
    if repaired:
        await db.flush()
    return repaired


async def models_for_owner(db: AsyncSession, tenant_id: str) -> list[ModelRecord]:
    query = model_records().where(TenantModelProvider.tenant_id == tenant_id)
    rows = [(row[0], row[1], row[2]) for row in (await db.execute(query)).all()]
    ranks = model_ranks()
    return sorted(rows, key=lambda item: (provider_order(item[2].provider_name), item[1].instance_name, -ranks.get((item[2].provider_name, item[0].model_name), 500), item[0].model_name, item[0].id))


async def instances_for_owner(db: AsyncSession, tenant_id: str) -> list[tuple[TenantModelInstance, TenantModelProvider]]:
    """Every instance of the owner, including those without models, in provider order."""
    query = select(TenantModelInstance, TenantModelProvider).join(TenantModelProvider, TenantModelInstance.provider_id == TenantModelProvider.id).where(TenantModelProvider.tenant_id == tenant_id)
    rows = [tuple(row) for row in (await db.execute(query)).all()]
    return sorted(rows, key=lambda item: (*provider_order(item[1].provider_name), item[0].instance_name))


async def require_unreferenced(db: AsyncSession, rows: list[ModelRecord]) -> None:
    """Apply the project policy at one seam before the lifecycle deletes rows."""
    references = await collect_blocking_model_references(db, rows)
    if references:
        raise ModelConflict("Model is referenced; update its consumers before deletion", references)


async def delete_models(db: AsyncSession, rows: list[ModelRecord]) -> None:
    identifiers = [row.id for row, *_ in rows]
    if identifiers:
        # A reservation takes FOR KEY SHARE on its registration. Wait for it
        # before reading active jobs and exclude new reservations through commit.
        await db.execute(select(TenantModel.id).where(TenantModel.id.in_(identifiers)).order_by(TenantModel.id).with_for_update())
        await require_unreferenced(db, rows)
        await db.execute(delete(TenantModel).where(TenantModel.id.in_(identifiers)))


async def delete_provider(db: AsyncSession, tenant_id: str, provider_name: str) -> None:
    await lock_owner(db, tenant_id)
    provider = await provider_for_owner(db, tenant_id, provider_name)
    rows = [row for row in await models_for_owner(db, tenant_id) if row[2].id == provider.id]
    await delete_models(db, rows)
    await db.execute(delete(TenantModelInstance).where(TenantModelInstance.provider_id == provider.id))
    await db.delete(provider)


async def delete_instances(db: AsyncSession, tenant_id: str, provider_name: str, instance_names: list[str]) -> None:
    await lock_owner(db, tenant_id)
    instances = {(await instance_for_owner(db, tenant_id, provider_name, name))[1] for name in instance_names}
    identifiers = {instance.id for instance in instances}
    rows = [row for row in await models_for_owner(db, tenant_id) if row[1].id in identifiers]
    await delete_models(db, rows)
    for instance in instances:
        await db.delete(instance)


async def _default_selection_instance(db: AsyncSession, tenant_id: str, model_provider: str, model_instance: str, model_id: str) -> tuple[TenantModelProvider, TenantModelInstance]:
    # The legacy admin client expands name@provider to a literal "default".
    # Resolve its missing alias only during the write. Runtime reads remain ID-only.
    if model_id or model_instance != "default":
        return await instance_for_owner(db, tenant_id, model_provider, model_instance)
    provider = await provider_for_owner(db, tenant_id, model_provider)
    instances = select(TenantModelInstance).where(TenantModelInstance.provider_id == provider.id)
    exact = await db.scalar(instances.where(TenantModelInstance.instance_name == "default"))
    if exact is not None:
        return provider, exact
    active = (await db.scalars(instances.where(TenantModelInstance.status == "active").limit(2))).all()
    if len(active) != 1:
        raise LookupError("Instance not found")
    logging.warning("Resolved legacy default to the provider's only active instance")
    return provider, active[0]


def _builtin_embedding(owner: Tenant) -> dict[str, Any] | None:
    name = settings.builtin_embedding_name()
    if not name or len(name + "@Builtin") > 128 or not name.isprintable() or owner.status != StatusEnum.VALID.value:
        return None
    if not settings.builtin_embedding_endpoint(settings.EMBEDDING_CFG.get("base_url")):
        return None
    return {"model_type": "embedding", "model_id": "", "model_provider": "Builtin", "model_instance": "default", "model_name": name, "enable": True}


async def set_default(db: AsyncSession, tenant_id: str, model_type: str, model_id: str, *, model_provider: str = "", model_instance: str = "", model_name: str = "") -> None:
    owner = await lock_owner(db, tenant_id)
    model_type = canonical_model_type(model_type)
    field = DEFAULT_MODEL_FIELDS[model_type]
    if not model_id and model_provider == "Builtin":
        builtin = _builtin_embedding(owner)
        if not builtin or model_type != "embedding" or model_instance != "default" or model_name != builtin["model_name"]:
            raise LookupError("Builtin model unavailable")
        owner.embd_id = model_name + "@Builtin"
        owner.tenant_embd_id = None
        await db.flush()
        return
    if model_id or model_name:
        query = model_records().where(TenantModelProvider.tenant_id == tenant_id)
        if model_id:
            query = query.where(TenantModel.id == model_id)
        if model_provider and model_instance:
            provider, instance = await _default_selection_instance(db, tenant_id, model_provider, model_instance, model_id)
            query = query.where(TenantModel.provider_id == provider.id, TenantModel.instance_id == instance.id)
        elif model_provider:
            provider = await provider_for_owner(db, tenant_id, model_provider)
            query = query.where(TenantModel.provider_id == provider.id)
        elif model_instance:
            query = query.where(TenantModelInstance.instance_name == model_instance)
        if model_name:
            query = query.where(TenantModel.model_name == model_name)
        row = (await db.execute(query)).one_or_none()
        if row is None:
            raise LookupError("Model not found")
        model_id = row[0].id
        if row[0].model_type == 0:
            await repair_missing_model_types(db, tenant_id, model_id=model_id)
            await db.refresh(row[0], attribute_names=["model_type"])
        try:
            model_config(*row, capability=model_type)
        except LookupError as exc:
            raise ValueError("Model is not active for the requested capability") from exc
    setattr(owner, field, model_id)
    setattr(owner, "tenant_" + field, model_id or None)
    await db.flush()


async def defaults_for_owner(db: AsyncSession, tenant_id: str, *, include_builtin: bool = False) -> dict[str, Any]:
    owner = await db.get(Tenant, tenant_id)
    if owner is None:
        raise LookupError("Tenant not found")
    rows = {model.id: (model, instance, provider) for model, instance, provider in await models_for_owner(db, tenant_id)}
    builtin = _builtin_embedding(owner)
    models = []
    for capability, field in DEFAULT_MODEL_FIELDS.items():
        identifier = getattr(owner, "tenant_" + field)
        row = rows.get(identifier)
        if row:
            model, instance, provider = row
            models.append(
                {
                    "model_type": capability,
                    "model_id": model.id,
                    "model_provider": provider.provider_name,
                    "model_instance": instance.instance_name,
                    "model_name": model.model_name,
                    "enable": capability in model.model_types and model_projection(*row)["effective_status"] == "active",
                }
            )
        elif identifier is None and capability == "embedding" and builtin and settings.builtin_embedding_name(getattr(owner, field) or ""):
            models.append(builtin)
    result = {"models": models}
    if include_builtin:
        result["builtin_models"] = [builtin] if builtin else []
    return result


async def resolve_config(db: AsyncSession, tenant_id: str, model_id: str, model_type: str) -> dict[str, Any]:
    from api.db.services.tenant_llm_service import TenantLLMService

    query = model_records().where(TenantModelProvider.tenant_id == tenant_id, TenantModel.id == model_id)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise LookupError("Model is unavailable for the requested capability")
    return TenantLLMService.decode_model_config(model_config(*row, capability=model_type))


async def instance_chat_config(db: AsyncSession, tenant_id: str, provider_name: str, instance_name: str, model_name: str) -> dict[str, Any]:
    """Resolve an active registered model under the selected owner and instance."""
    from api.db.services.tenant_llm_service import TenantLLMService

    provider, instance = await instance_for_owner(db, tenant_id, provider_name, instance_name)
    query = model_records().where(
        TenantModelProvider.tenant_id == tenant_id,
        TenantModel.provider_id == provider.id,
        TenantModel.instance_id == instance.id,
        TenantModel.model_name == model_name,
    )
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise LookupError("Model not found")
    config = TenantLLMService.decode_model_config(model_config(*row, capability="chat"))
    config["api_key"] = config.get("api_key_payload", config["api_key"])
    return config
