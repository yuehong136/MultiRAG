"""Resolve a registered tenant model and its provider instance."""

import json
from typing import Any

from sqlalchemy import Select, and_, func, select
from sqlalchemy.orm import Session

from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS, parse_model_id
from api.db.provider_catalog import regional_provider
from api.db.services.somark_settings import parser_credential
from common import settings
from common.constants import canonical_model_type


def populate_model_labels(db: Session, user_id: str, rows: list[dict[str, Any]]) -> None:
    """Decorate a response page with labels for the viewer's own active model registrations."""
    fields = {"llm_id": MODEL_TYPE_BITS["chat"], "embd_id": MODEL_TYPE_BITS["embedding"]}
    bindings: list[tuple[dict[str, Any], str, str]] = []
    for row in rows:
        if row.get("tenant_id") != user_id:
            continue
        for field in fields:
            if field not in row:
                continue
            # A stale explicit binding must never resolve to a different registration.
            binding = row.get(f"tenant_{field}")
            reference = binding if binding not in (None, "") else row[field]
            if model_id := parse_model_id(reference):
                bindings.append((row, field, model_id))
    if not bindings:
        return
    ids = {model_id for _, _, model_id in bindings}
    query = (
        select(TenantModel.id, TenantModel.model_type, TenantModel.model_name, TenantModelInstance.instance_name, TenantModelProvider.provider_name)
        .select_from(TenantModel)
        .join(TenantModelInstance, (TenantModelInstance.id == TenantModel.instance_id) & (TenantModelInstance.provider_id == TenantModel.provider_id))
        .join(TenantModelProvider, TenantModelProvider.id == TenantModel.provider_id)
        .where(
            TenantModel.id.in_(ids),
            TenantModelProvider.tenant_id == user_id,
            TenantModel.status == "active",
            TenantModelInstance.status == "active",
            TenantModelProvider.status == "active",
        )
    )
    labels = {
        key: (mask, f"{model.strip()}@{instance.strip()}@{provider.strip()}")
        for key, mask, model, instance, provider in db.execute(query)
        if all(part and part.strip() for part in (model, instance, provider))
    }
    for row, field, model_id in bindings:
        label = labels.get(model_id)
        if label and label[0] & fields[field]:
            row[field] = label[1]
            row[f"tenant_{field}"] = model_id


def _lookup_factory_llm_info(provider_name: str, pure_model_name: str, extra_fields: dict[str, Any]) -> dict[str, Any] | None:
    target = regional_provider(provider_name, extra_fields.get("region") or "")
    for factory in settings.FACTORY_LLM_INFOS:
        if factory["name"] == target:
            return next((entry for entry in factory.get("llm", []) if entry["llm_name"] == pure_model_name), None)
    return None


ModelRecord = tuple[TenantModel, TenantModelInstance, TenantModelProvider]


def model_records() -> Select[TenantModel, TenantModelInstance, TenantModelProvider]:
    return (
        select(TenantModel, TenantModelInstance, TenantModelProvider)
        .join(TenantModelInstance, and_(TenantModel.instance_id == TenantModelInstance.id, TenantModel.provider_id == TenantModelInstance.provider_id))
        .join(TenantModelProvider, TenantModel.provider_id == TenantModelProvider.id)
    )


def extractor_model_id(db: Session, tenant_id: str, reference: str) -> str:
    """Resolve a saved ingestion selector to one active tenant registration."""
    reference = reference.strip()
    if identifier := parse_model_id(reference.removeprefix("model:")):
        return identifier
    parts = reference.rsplit("@", 2)
    if not tenant_id or len(parts) < 2 or not all(part.strip() for part in parts):
        raise LookupError("Invalid extractor model reference")
    name, provider_name = parts[0], parts[-1]
    instance_name = parts[1] if len(parts) == 3 else "default"
    providers = select(TenantModelProvider.id).where(TenantModelProvider.tenant_id == tenant_id)
    provider_id = db.scalar(providers.where(TenantModelProvider.provider_name == provider_name))
    if not provider_id:
        matches = db.scalars(providers.where(func.lower(TenantModelProvider.provider_name) == provider_name.lower()).limit(2)).all()
        if len(matches) != 1:
            raise LookupError("Extractor provider unavailable")
        provider_id = matches[0]
    instances = select(TenantModelInstance.id).where(TenantModelInstance.provider_id == provider_id)
    instance_id = db.scalar(instances.where(TenantModelInstance.instance_name == instance_name))
    if not instance_id and instance_name == "default":
        active = db.scalars(instances.where(TenantModelInstance.status == "active").limit(2)).all()
        if len(active) == 1:
            instance_id = active[0]
    if not instance_id:
        raise LookupError("Extractor instance unavailable or ambiguous")
    query = (
        model_records()
        .with_only_columns(TenantModel.id)
        .where(
            TenantModelProvider.tenant_id == tenant_id,
            TenantModelProvider.id == provider_id,
            TenantModelProvider.status == "active",
            TenantModelInstance.id == instance_id,
            TenantModelInstance.status == "active",
            TenantModel.model_name == name,
            TenantModel.status == "active",
            TenantModel.model_type.bitwise_and(MODEL_TYPE_BITS["chat"]) != 0,
        )
    )
    matches = db.scalars(query.limit(2)).all()
    if len(matches) != 1:
        raise LookupError("Extractor chat model unavailable")
    return matches[0]


def model_for_id(db: Session, identifier: str, tenant_id: str | None = None, *, allowed_tenant_ids: set[str] | None = None) -> ModelRecord:
    if parse_model_id(identifier) is None:
        raise LookupError("Invalid model ID")
    if not tenant_id and not allowed_tenant_ids:
        raise LookupError("No authorization for tenant model.")
    if allowed_tenant_ids is not None and (not allowed_tenant_ids or (tenant_id is not None and tenant_id not in allowed_tenant_ids)):
        raise LookupError("No authorization for tenant model.")
    query = model_records().where(TenantModel.id == identifier)
    if tenant_id is not None:
        query = query.where(TenantModelProvider.tenant_id == tenant_id)
    if allowed_tenant_ids is not None:
        query = query.where(TenantModelProvider.tenant_id.in_(allowed_tenant_ids))
    row = db.execute(query).one_or_none()
    if row is None:
        raise LookupError("Model not found or not authorized")
    return (row[0], row[1], row[2])


def model_config(model: TenantModel, instance: TenantModelInstance, provider: TenantModelProvider, *, capability: str | None = None) -> dict[str, Any]:
    if (model.status, instance.status, provider.status) != ("active", "active", "active"):
        raise LookupError("Model is unavailable")
    types = model.model_types
    if capability is None:
        if len(types) != 1:
            raise LookupError("Model capability is required for a model with multiple capabilities")
        capability = types[0]
    capability = canonical_model_type(capability)
    if not model.model_type & MODEL_TYPE_BITS.get(capability, 0):
        raise LookupError("Model does not support the requested capability")
    info = _lookup_factory_llm_info(provider.provider_name, model.model_name, {"region": instance.region}) or {}
    max_tokens = model.max_tokens if "max_tokens" in model.extra else info.get("max_tokens", 8192)
    max_output = model.extra.get("max_output", info.get("max_completion_tokens"))
    credential = instance.api_key
    if provider.provider_name == "SoMark" and capability == "ocr":
        credential = parser_credential(credential, instance.base_url, model.extra)
    try:
        payload = json.loads(credential)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and "is_tools" in payload:
        payload.pop("is_tools")
        credential = json.dumps(payload, ensure_ascii=False)
    return {
        "id": model.id,
        "tenant_id": provider.tenant_id,
        "llm_name": model.model_name,
        "llm_factory": provider.provider_name,
        "mdl_type": capability,
        "model_types": types,
        "status": "1",
        "max_tokens": max_tokens,
        **({"max_output": max_output} if max_output is not None and capability in {"chat", "image2text"} else {}),
        "used_tokens": model.used_tokens,
        "is_tools": model.is_tools,
        "api_key": credential,
        "api_base": instance.base_url,
        "region": instance.region,
        "instance_id": instance.id,
        "instance_name": instance.instance_name,
        "reference": model.id,
    }


def resolve_model_config(db: Session, config: dict[str, Any]) -> dict[str, Any]:
    identifier, tenant_id = config.get("id"), config.get("tenant_id")
    if identifier is None or not tenant_id:
        return config
    return {**config, **model_config(*model_for_id(db, identifier, tenant_id), capability=config.get("mdl_type"))}
