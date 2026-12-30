"""Read an owned connection's catalog and append selected declarations atomically."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import DiscoveredModel, DiscoveryInput, ModelImportInput
from api.db.services import model_provider_service as service
from core.llm.model_meta import DiscoveryError


@dataclass(frozen=True)
class Catalog:
    instance_id: str
    supports_remote: bool
    remote: bool
    version: str
    items: list[DiscoveredModel]

    def public(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "supports_remote": self.supports_remote,
            "remote": self.remote,
            "version": self.version,
            "total": len(self.items),
            "items": [item.model_dump() for item in self.items],
        }


def _revision(provider: TenantModelProvider, instance: TenantModelInstance) -> tuple[Any, ...]:
    # Only public identifiers and change stamps participate in the version.
    return (provider.id, provider.status, instance.id, instance.update_time, instance.status, instance.region)


def _credential(provider: str, stored: str) -> str:
    # The compatible chat adapter can store extra non-transport settings in the key envelope.
    if provider == "OpenAI-API-Compatible" and stored.startswith("{"):
        key = json.loads(stored).get("api_key")
        if not isinstance(key, str) or not key:
            raise ValueError("Missing saved credential")
        return key
    return stored


def _check_disclosure(key: str, items: list[DiscoveredModel]) -> None:
    tokens = [key]
    if key.startswith("{"):
        envelope = json.loads(key)
        tokens.extend(envelope.get(field) for field in ("api_key", "access_token", "fish_audio_ak", "ark_api_key"))
    for item in items:
        if item.source == "remote" and any(
            isinstance(token, str) and token and (token in (item.model_name, item.display_name) or (len(token) >= 8 and (token in item.model_name or token in item.display_name))) for token in tokens
        ):
            raise DiscoveryError("Invalid discovery response")


async def _owned(db: AsyncSession, owner: str, provider_name: str, instance_id: str) -> tuple[TenantModelProvider, TenantModelInstance]:
    provider, instance = await service.instance_for_owner(db, owner, provider_name, instance_id)
    if instance.id != instance_id:
        raise LookupError("Instance not found")
    return provider, instance


async def read_catalog(db: AsyncSession, owner: str, provider_name: str, instance_id: str, *, remote: bool, for_import: bool = False) -> tuple[Catalog, TenantModelProvider, TenantModelInstance]:
    from core.llm import ModelMeta

    if for_import and not remote:
        await service.lock_owner(db, owner)
    provider, instance = await _owned(db, owner, provider_name, instance_id)
    name = provider.provider_name
    revision = _revision(provider, instance)
    region = service.instance_projection(instance, provider)["region"]
    supports_remote = name in ModelMeta and instance.status == provider.status == "active" and (name != "HuggingFace" or bool(instance.base_url))
    if remote:
        if not supports_remote:
            raise ValueError("Remote discovery is unavailable for this connection")
        saved = (instance.api_key, instance.base_url)
        if db.new or db.dirty or db.deleted:
            raise ValueError("Discovery requires a clean transaction")
        await db.rollback()
        # Release the read transaction for network I/O. Never allow a client
        # to redirect a saved credential or override the stored region.
        try:
            key = _credential(name, saved[0])
            request = DiscoveryInput(api_key=key, base_url=saved[1], region=region)
            items = await service.discover_models(name, request, preserve_presets=True)
            _check_disclosure(key, items)
        except (ValueError, LookupError):
            raise DiscoveryError("Unable to retrieve the saved connection's model list") from None
        if for_import:
            await service.lock_owner(db, owner)
        provider, instance = await _owned(db, owner, provider_name, instance_id)
        if revision != _revision(provider, instance) or saved != (instance.api_key, instance.base_url):
            raise service.ModelConflict("Connection changed during discovery")
    else:
        items = sorted(service.static_discoveries(name, region).values(), key=lambda item: item.model_name)
    content = json.dumps([revision, remote, [item.model_dump() for item in items]], sort_keys=True).encode()
    return Catalog(instance.id, supports_remote, remote, hashlib.sha256(content).hexdigest(), items), provider, instance


async def import_models(db: AsyncSession, owner: str, provider_name: str, instance_id: str, selection: ModelImportInput) -> dict[str, Any]:
    catalog, provider, instance = await read_catalog(db, owner, provider_name, instance_id, remote=selection.remote, for_import=True)
    if selection.version != catalog.version:
        raise service.ModelConflict("Catalog changed. Refresh and review the selection")
    candidates = {item.model_name: item for item in catalog.items}
    if any(model.model_name not in candidates for model in selection.models):
        raise ValueError("Selected model is not in the catalog")
    existing = set(await db.scalars(select(TenantModel.model_name).where(TenantModel.instance_id == instance.id)))
    added: list[TenantModel] = []
    skipped: list[str] = []
    for model in selection.models:
        name = model.model_name
        if name in existing:
            skipped.append(name)
            continue
        service.validate_video_model(provider.provider_name, name, model.model_types)
        service.validate_options(provider.provider_name, model.model_types, {**model.extra, "is_tools": model.is_tools})
        thinking = "chat" in model.model_types and "thinking" in candidates[name].features
        extra: dict[str, bool | int] = {"thinking": thinking}
        output = candidates[name].max_output
        if output is not None and {"chat", "image2text"}.intersection(model.model_types):
            extra["max_output"] = output
        added.append(service.registered_model(provider, instance, model, extra=extra))
    db.add_all(added)
    await db.flush()
    return {"instance_id": instance.id, "added": [service.model_projection(model, instance, provider) for model in added], "skipped": skipped}
