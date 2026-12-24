"""Management operations of the model gateway.

Every function works inside the caller's transaction and scopes its queries
to one owner tenant; commit, rollback and HTTP mapping stay with the route.
There is no publishing: the catalog lists every registered model, and an
operator only switches models off, names them or limits them.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import Integer, and_, case, cast, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import GatewayDailyUsage, GatewayKey, GatewayModelHealth, GatewayModelSetting, GatewayRequestLog, GatewaySetting
from api.model_gateway import catalog, web_search
from api.model_gateway.directory import CALLABLE, Directory, DirectoryModel, load_directory, supports_vision, transcription_endpoints
from api.model_gateway.keys import issue_key, redact_key, reissue_key
from api.model_gateway.limits import IMAGE_USD, QUOTA_WINDOWS, TOKENS, USD, Quota, QuotaUse, nano_usd
from api.model_gateway.price_refresh import refresher_of
from api.model_gateway.pricing import resolve_price
from api.model_gateway.schemas import (
    CatalogInstancePatch,
    CatalogModelPatch,
    GatewayKeyCreate,
    GatewayKeyImport,
    GatewayKeyPatch,
    GatewayKeyRotate,
    GatewaySettingsPatch,
    WebSearchSettings,
    WebSearchTrial,
)
from api.model_gateway.store import ended_since, logged_budget_nano_usd, quotas_of, window_opened
from common.app_config import ModelGatewayConfig, get_app_config

USAGE_GROUPS = ("key", "model", "day", "end_user")
OVERVIEW_DAYS = (1, 7, 30)
_RECENT_WINDOW = timedelta(days=7)
# A health check older than three rounds (or a quarter of an hour, with short intervals) is not shown.
_HEALTH_MIN_FRESH_SECONDS = 900
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", ""})
_HEALTH_TIMEOUT_SECONDS = 1.0


class GatewayNotFound(LookupError):
    """The gateway resource does not exist for this owner."""


class GatewayConflict(Exception):
    """The requested change contradicts the resource's current state."""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


# --- catalog ---------------------------------------------------------------


def _catalog_model_view(model: DirectoryModel, requests: dict[str, int], health: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        # The latest background health check; None while checks are off or none is recent.
        "health": health.get(model.model_id),
        "model_id": model.model_id,
        "model_name": model.model_name,
        "provider": model.provider,
        "instance_id": model.instance_id,
        "instance_name": model.instance_name,
        "model_types": list(model.model_types),
        "servable_types": list(model.servable_types),
        "supports_vision": supports_vision(model),
        # ``anthropic`` models are called on /v1/messages only; the rest speak the OpenAI protocol.
        "protocol": catalog.dialect_of(model.provider) or "openai",
        # The data plane endpoints the model can be called on.
        "endpoints": [
            name
            for kind in model.servable_types
            for name in (
                catalog.chat_endpoints(model.provider)
                if kind == "chat"
                else catalog.image_endpoints(model.provider)
                if kind == catalog.IMAGE_GENERATION
                else ("videos",)
                if kind == catalog.VIDEO_GENERATION
                else transcription_endpoints(model.provider, model.model_name)
                if kind == catalog.SPEECH_TO_TEXT
                else (catalog.SPEECH,)
                if kind == catalog.TEXT_TO_SPEECH
                else ("embeddings" if kind == "embedding" else kind,)
            )
        ],
        "state": model.state,
        "reason": model.reason,
        "enabled": model.enabled,
        "enabled_by_default": model.enabled_by_default,
        "call_name": model.call_name,
        "names": list(model.names),
        "alias": model.alias,
        "preferred": model.preferred,
        "shares_name": model.shares_name,
        "weight": model.weight,
        "order": model.order,
        # Names this model serves together with other callable models.
        "pools": [{"name": name, "deployments": count} for name, count in model.pools],
        "description": model.description,
        "rpm_limit": model.limits.rpm,
        "tpm_limit": model.limits.tpm,
        "max_parallel_requests": model.limits.max_parallel,
        "requests_7d": requests.get(model.model_id, 0),
        **_pricing_view(model),
    }


def _rate(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def _pricing_view(model: DirectoryModel) -> dict[str, Any]:
    """The price a call is charged at and the context limits LiteLLM lists for the model."""
    price = resolve_price(model.provider, model.model_name, model.custom_price)
    custom = model.custom_price.base if model.custom_price is not None else None
    # A model priced by the image, by the second of audio or by the length of its text has no price per token to show.
    images = price.images if price is not None else None
    by_tokens = price is not None and price.by_tokens
    return {
        "pricing": (
            {
                "source": price.source,
                "input_cost_per_token": _rate(price.base.input) if by_tokens else None,
                "output_cost_per_token": _rate(price.base.output) if by_tokens else None,
                "cache_read_input_token_cost": _rate(price.base.cache_read),
                # What an image token is charged at where that differs from text, as an image model's output does;
                # ``None`` charges it like any other token read or made.
                "input_cost_per_image_token": _rate(price.base.input_image),
                "output_cost_per_image_token": _rate(price.base.output_image),
                # What a model priced by the image charges for an image it is given and for one it makes: the
                # lowest and the highest of its steps, which go by the size of the image.
                "input_cost_per_image": _rate(images.input) if images is not None else None,
                "output_cost_per_image": [_rate(rate) for rate in images.span()] if images is not None else None,
                # What a transcription is charged for the audio: by the second where its service counts time, and what an
                # audio token costs where it counts tokens and prices them apart from text.
                "cost_per_second": _rate(price.per_second),
                "input_cost_per_audio_token": _rate(price.base.input_audio) if catalog.SPEECH_TO_TEXT in model.servable_types else None,
                # What speech is charged for: a character of the text, or a token of the sound where that is priced apart.
                "input_cost_per_character": _rate(price.per_character),
                "output_cost_per_audio_token": _rate(price.base.output_audio) if catalog.TEXT_TO_SPEECH in model.servable_types else None,
                # Larger prompts are charged at other rates.
                "tiered": bool(price.above or price.ranges),
            }
            if price is not None
            else None
        ),
        "custom_pricing": (
            {"input_cost_per_token": _rate(custom.input), "output_cost_per_token": _rate(custom.output), "cache_read_input_token_cost": _rate(custom.cache_read)} if custom is not None else None
        ),
        "max_input_tokens": price.max_input_tokens if price is not None else None,
        "max_output_tokens": price.max_output_tokens if price is not None else None,
    }


async def _requests_by_model(db: AsyncSession, tenant_id: str, since: datetime) -> dict[str, int]:
    log = GatewayRequestLog
    query = select(log.upstream_model_id, func.count()).where(log.tenant_id == tenant_id, log.started_at >= since, log.upstream_model_id.is_not(None)).group_by(log.upstream_model_id)
    return {model_id: int(count) for model_id, count in (await db.execute(query)).all() if model_id is not None}


async def _health_by_model(db: AsyncSession, tenant_id: str) -> dict[str, dict[str, Any]]:
    """Each model's latest health check, leaving out results too old to mean anything."""
    interval = get_app_config().model_gateway.health_check_interval_seconds
    if interval <= 0:
        return {}
    cutoff = datetime.now(UTC) - timedelta(seconds=max(3 * interval, _HEALTH_MIN_FRESH_SECONDS))
    rows = (await db.scalars(select(GatewayModelHealth).where(GatewayModelHealth.tenant_id == tenant_id, GatewayModelHealth.checked_at >= cutoff))).all()
    return {
        row.model_id: {
            "status": row.status,
            "status_code": row.status_code,
            "error_message": row.error_message,
            "response_time_ms": row.response_time_ms,
            "checked_at": _iso(row.checked_at),
            # Why it is not healthy, and whether a probe or real traffic says so.
            "failure_class": row.failure_class,
            "source": row.source,
        }
        for row in rows
    }


async def _catalog_of(db: AsyncSession, tenant_id: str, directory: Directory) -> dict[str, Any]:
    requests = await _requests_by_model(db, tenant_id, datetime.now(UTC) - _RECENT_WINDOW)
    health = await _health_by_model(db, tenant_id)
    return {
        "new_models_enabled": directory.new_models_enabled,
        "model_routes": [{"pattern": pattern, "model": model} for pattern, model in directory.routes],
        "web_search": _search_view(await db.scalar(select(GatewaySetting.web_search).where(GatewaySetting.tenant_id == tenant_id))),
        "connections": [{"instance_id": item.instance_id, "instance_name": item.instance_name, "provider": item.provider} for item in directory.connections],
        "models": [_catalog_model_view(model, requests, health) for model in directory.models],
    }


def _search_view(stored: Any) -> dict[str, Any] | None:
    """The search service as its owner may see it: everything but the key."""
    settings = web_search.settings_of(stored)
    if settings is None:
        return None
    return {"provider": settings.provider, "api_base": settings.api_base or None, "max_results": settings.max_results, "has_api_key": bool(settings.api_key)}


def _search_settings(wanted: WebSearchSettings, stored: Any) -> dict[str, Any]:
    """A search service as it is stored, complete: with the key it already had when none is given for it again."""
    known = web_search.settings_of(stored)
    needs_key, needs_address = web_search.PROVIDERS[wanted.provider]
    api_key = wanted.api_key or (known.api_key if known is not None and known.provider == wanted.provider else "")
    if needs_key and not api_key:
        raise ValueError("This search service needs an API key.")
    if needs_address and not wanted.api_base:
        raise ValueError("This search service needs its address.")
    return {"provider": wanted.provider, "api_key": api_key, "api_base": wanted.api_base or "", "max_results": wanted.max_results}


async def try_web_search(db: AsyncSession, tenant_id: str, body: WebSearchTrial) -> dict[str, Any]:
    """Run one search at a service, saved or not, so its owner sees what callers' models would get."""
    stored = await db.scalar(select(GatewaySetting.web_search).where(GatewaySetting.tenant_id == tenant_id))
    settings = web_search.settings_of(_search_settings(body, stored))
    assert settings is not None
    started = datetime.now(UTC)
    try:
        hits = await web_search.search(settings, body.query, web_search.SearchTool(name="web_search"))
    except web_search.SearchFailed as error:
        return {"ok": False, "error_code": error.code, "detail": error.detail, "results": [], "duration_ms": int((datetime.now(UTC) - started).total_seconds() * 1000)}
    results = [{"title": hit.title, "url": hit.url, "snippet": hit.snippet[:300], "date": hit.date} for hit in hits]
    return {"ok": True, "error_code": None, "detail": "", "results": results, "duration_ms": int((datetime.now(UTC) - started).total_seconds() * 1000)}


async def catalog_view(db: AsyncSession, tenant_id: str) -> dict[str, Any]:
    # The main API has no refresh loop of its own: looking at the catalog starts a refresh when one is due.
    refresher = refresher_of(get_app_config().model_gateway)
    if refresher is not None:
        refresher.kick()
    return await _catalog_of(db, tenant_id, await load_directory(db, tenant_id, with_connections=True))


async def _settings_rows(db: AsyncSession, tenant_id: str, actor_id: str, models: list[DirectoryModel]) -> dict[str, GatewayModelSetting]:
    """Each model's settings row, created with its current state where missing."""
    if models:
        values = [{"id": uuid.uuid4().hex, "tenant_id": tenant_id, "model_id": model.model_id, "enabled": model.enabled, "created_by": actor_id} for model in models]
        await db.execute(insert(GatewayModelSetting).values(values).on_conflict_do_nothing(index_elements=["tenant_id", "model_id"]))
    ids = [model.model_id for model in models]
    rows = (
        await db.scalars(
            select(GatewayModelSetting).where(GatewayModelSetting.tenant_id == tenant_id, GatewayModelSetting.model_id.in_(ids)).with_for_update().execution_options(populate_existing=True)
        )
    ).all()
    return {row.model_id: row for row in rows}


async def update_catalog_model(db: AsyncSession, tenant_id: str, actor_id: str, model_id: str, body: CatalogModelPatch) -> dict[str, Any]:
    directory = await load_directory(db, tenant_id)
    model = directory.model(model_id)
    if model is None:
        raise GatewayNotFound(str(model_id))
    changes = body.model_dump(exclude_unset=True)
    for required in ("enabled", "preferred"):
        if changes.get(required) is None:
            changes.pop(required, None)
    alias = changes.get("alias")
    if alias is not None:
        holder = directory.lookup(alias)
        # Sharing another model's alias joins its deployments; its other names stay its own.
        if holder is not None and holder.model_id != model_id and holder.alias != alias:
            raise GatewayConflict("Another model already answers to this name")
    row = (await _settings_rows(db, tenant_id, actor_id, [model]))[model_id]
    if changes.get("preferred"):
        rivals = [item.model_id for item in directory.models if item.model_name == model.model_name and item.model_id != model_id]
        if rivals:
            await db.execute(update(GatewayModelSetting).where(GatewayModelSetting.tenant_id == tenant_id, GatewayModelSetting.model_id.in_(rivals)).values(preferred=False, updated_by=actor_id))
    if "order" in changes:
        changes["deployment_order"] = changes.pop("order")
    for name, value in changes.items():
        setattr(row, name, value)
    row.updated_by = actor_id
    await db.flush()
    updated = (await load_directory(db, tenant_id)).model(model_id)
    assert updated is not None
    return _catalog_model_view(updated, await _requests_by_model(db, tenant_id, datetime.now(UTC) - _RECENT_WINDOW), await _health_by_model(db, tenant_id))


async def update_catalog_instance(db: AsyncSession, tenant_id: str, actor_id: str, instance_id: str, body: CatalogInstancePatch) -> dict[str, Any]:
    directory = await load_directory(db, tenant_id, with_connections=True)
    if not any(item.instance_id == instance_id for item in directory.connections):
        raise GatewayNotFound(instance_id)
    models = [model for model in directory.models if model.instance_id == instance_id]
    for row in (await _settings_rows(db, tenant_id, actor_id, models)).values():
        row.enabled = body.enabled
        row.updated_by = actor_id
    await db.flush()
    return await catalog_view(db, tenant_id)


async def update_settings(db: AsyncSession, tenant_id: str, actor_id: str, body: GatewaySettingsPatch) -> dict[str, Any]:
    """Change the default for models nobody switched; models that exist now keep their state."""
    directory = await load_directory(db, tenant_id)
    enabled = directory.new_models_enabled if body.new_models_enabled is None else body.new_models_enabled
    routes = [{"pattern": pattern, "model": model} for pattern, model in directory.routes]
    if body.model_routes is not None:
        for route in body.model_routes:
            # A rule that leads nowhere would turn every name it matches into "model not found".
            if not directory.deployments(route.model):
                raise ValueError(f"No model is called '{route.model}'.")
        routes = [{"pattern": route.pattern, "model": route.model} for route in body.model_routes]
    if enabled != directory.new_models_enabled:
        await _settings_rows(db, tenant_id, actor_id, [model for model in directory.models if model.enabled_by_default])
    search = await db.scalar(select(GatewaySetting.web_search).where(GatewaySetting.tenant_id == tenant_id))
    if "web_search" in body.model_fields_set:
        search = _search_settings(body.web_search, search) if body.web_search is not None else None
    values = {"new_models_enabled": enabled, "model_routes": routes or None, "web_search": search, "updated_by": actor_id}
    statement = insert(GatewaySetting).values(id=uuid.uuid4().hex, tenant_id=tenant_id, **values)
    await db.execute(statement.on_conflict_do_update(index_elements=["tenant_id"], set_=values))
    await db.flush()
    return await catalog_view(db, tenant_id)


# --- keys --------------------------------------------------------------------


def _key_view(row: GatewayKey, quotas: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "tags": row.tags,
        "redacted_key": f"imported:{row.id[:8]}..." if row.import_digest and row.rotated_at is None else redact_key(row.id),
        "status": row.status,
        "expires_at": _iso(row.expires_at),
        "allow_all_models": row.allow_all_models,
        "allowed_model_ids": row.allowed_model_ids,
        "allowed_instance_ids": [str(item) for item in row.allowed_instance_ids or []],
        "rpm_limit": row.rpm_limit,
        "ipm_limit": row.ipm_limit,
        "tpm_limit": row.tpm_limit,
        "max_parallel_requests": row.max_parallel_requests,
        # Each quota with what was used of it in its current window and when that window ends
        # (null for a rolling window that is not open: it opens with the key's next call).
        "quotas": quotas,
        "last_used_at": _iso(row.last_used_at),
        "rotated_at": _iso(row.rotated_at),
        # Until when the secret replaced by the last rotation still works; None once it does not.
        "previous_key_expires_at": _iso(row.previous_secret_expires_at) if row.previous_secret_expires_at is not None and row.previous_secret_expires_at > datetime.now(UTC) else None,
        "created_by": row.created_by,
        "updated_by": row.updated_by,
        "create_time": row.create_time,
        "update_time": row.update_time,
    }


async def _owned_key(db: AsyncSession, tenant_id: str, key_id: str) -> GatewayKey:
    row = await db.scalar(select(GatewayKey).where(GatewayKey.tenant_id == tenant_id, GatewayKey.id == key_id))
    if row is None:
        raise GatewayNotFound(key_id)
    return row


async def _checked_model_ids(db: AsyncSession, tenant_id: str, model_ids: list[str]) -> list[str]:
    unique = list(dict.fromkeys(model_ids))
    if unique and not set(unique) <= {model.model_id for model in await catalog.registered_models(db, tenant_id)}:
        raise ValueError("allowed_model_ids contains a model this tenant has not registered")
    return unique


async def _checked_instance_ids(db: AsyncSession, tenant_id: str, instance_ids: list[str]) -> list[str]:
    unique = list(dict.fromkeys(instance_ids))
    if unique and not set(unique) <= {item.instance_id for item in await catalog.connections(db, tenant_id)}:
        raise ValueError("allowed_instance_ids contains a connection this tenant does not have")
    return unique


async def _quota_usage(db: AsyncSession, rows: list[GatewayKey]) -> dict[str, list[dict[str, Any]]]:
    """Where the quotas of each key stand: what was used of each in its current window and when that ends."""
    now = datetime.now(UTC)
    held = {row.id: quotas_of(row.quotas) for row in rows}
    # By key, window and unit: tokens, and money in billionths of a dollar.
    used: dict[tuple[str, str, str], int] = {}
    for window in QUOTA_WINDOWS:
        key_ids = [key_id for key_id, quotas in held.items() if any(quota.window == window and quota.span is None for quota in quotas)]
        if not key_ids:
            continue
        since = Quota(limit=1, window=window).period_start(now)
        # Calendar periods start at a UTC midnight, so whole days are exact.
        query = (
            select(
                GatewayDailyUsage.key_id,
                func.coalesce(func.sum(GatewayDailyUsage.total_tokens), 0),
                func.coalesce(func.sum(GatewayDailyUsage.budget_nano_usd), 0),
                func.coalesce(func.sum(GatewayDailyUsage.image_spend), 0),
            )
            .where(GatewayDailyUsage.key_id.in_(key_ids), GatewayDailyUsage.date >= since.date())
            .group_by(GatewayDailyUsage.key_id)
        )
        for key_id, tokens, budget_nano_usd, image_spend in (await db.execute(query)).all():
            used[(key_id, window, IMAGE_USD)] = nano_usd(image_spend) or 0
            used[(key_id, window, TOKENS)], used[(key_id, window, USD)] = int(tokens), int(budget_nano_usd)
    # Rolling windows open with a call at any instant, so their use is read from the logs: the calls that ended in each.
    opened: dict[tuple[str, str], datetime] = {}
    for row in rows:
        for quota in held[row.id]:
            start = window_opened(row.quota_windows, quota.window, quota.span, now) if quota.span is not None else None
            if start is not None:
                opened[(row.id, quota.window)] = start
    for (key_id, window), start in opened.items():
        since_start = select(func.coalesce(func.sum(GatewayRequestLog.total_tokens), 0), func.coalesce(func.sum(logged_budget_nano_usd()), 0)).where(
            GatewayRequestLog.key_id == key_id, *ended_since(start)
        )
        tokens, budget_nano_usd = (await db.execute(since_start)).one()
        used[(key_id, window, TOKENS)], used[(key_id, window, USD)] = int(tokens), int(budget_nano_usd)
    usage: dict[str, list[dict[str, Any]]] = {}
    for key_id, quotas in held.items():
        usage[key_id] = []
        for quota in quotas:
            span = quota.span
            if span is None:
                resets: datetime | None = quota.period_end(now)
            else:
                resets = opened[(key_id, quota.window)] + span if (key_id, quota.window) in opened else None
            usage[key_id].append(QuotaUse(quota, used.get((key_id, quota.window, quota.unit), 0), resets).view())
    return usage


async def _key_with_usage(db: AsyncSession, row: GatewayKey) -> dict[str, Any]:
    return _key_view(row, (await _quota_usage(db, [row]))[row.id])


async def list_keys(db: AsyncSession, tenant_id: str) -> list[dict[str, Any]]:
    rows = list((await db.scalars(select(GatewayKey).where(GatewayKey.tenant_id == tenant_id).order_by(GatewayKey.create_time.desc(), GatewayKey.id))).all())
    usage = await _quota_usage(db, rows)
    return [_key_view(row, usage[row.id]) for row in rows]


async def build_key(db: AsyncSession, tenant_id: str, actor_id: str, body: GatewayKeyCreate | GatewayKeyImport, key_id: str, secret_hash: str) -> GatewayKey:
    """Build an unpersisted key with the same tenant scope checks for creation and import."""
    return GatewayKey(
        id=key_id,
        tenant_id=tenant_id,
        name=body.name,
        description=body.description,
        tags=body.tags,
        secret_hash=secret_hash,
        status="active",
        expires_at=body.expires_at,
        allow_all_models=body.allow_all_models,
        allowed_model_ids=await _checked_model_ids(db, tenant_id, body.allowed_model_ids),
        allowed_instance_ids=await _checked_instance_ids(db, tenant_id, body.allowed_instance_ids),
        rpm_limit=body.rpm_limit,
        ipm_limit=body.ipm_limit,
        tpm_limit=body.tpm_limit,
        max_parallel_requests=body.max_parallel_requests,
        quotas=[quota.model_dump() for quota in body.quotas or []],
        quota_windows={},
        created_by=actor_id,
    )


async def create_key(db: AsyncSession, tenant_id: str, actor_id: str, body: GatewayKeyCreate) -> dict[str, Any]:
    issued = issue_key()
    row = await build_key(db, tenant_id, actor_id, body, issued.key_id, issued.secret_hash)
    db.add(row)
    await db.flush()
    # The only place the plaintext ever leaves the process.
    return {**await _key_with_usage(db, row), "key": issued.plaintext}


async def update_key(db: AsyncSession, tenant_id: str, actor_id: str, key_id: str, body: GatewayKeyPatch) -> dict[str, Any]:
    row = await _owned_key(db, tenant_id, key_id)
    if row.status == "revoked":
        raise GatewayConflict("A revoked key cannot be changed")
    changes = body.model_dump(exclude_unset=True)
    for required in ("name", "allow_all_models", "allowed_model_ids", "allowed_instance_ids", "status"):
        if changes.get(required) is None:
            changes.pop(required, None)
    if "allowed_model_ids" in changes:
        changes["allowed_model_ids"] = await _checked_model_ids(db, tenant_id, changes["allowed_model_ids"])
    if "allowed_instance_ids" in changes:
        changes["allowed_instance_ids"] = await _checked_instance_ids(db, tenant_id, changes["allowed_instance_ids"])
    if "quotas" in changes:
        # Null clears them like an empty list. A window whose quotas all go away is forgotten with them. Each quota is
        # stored whole: one that named no unit is of tokens, and says so.
        changes["quotas"] = [quota.model_dump() for quota in body.quotas or []]
        kept = {quota["window"] for quota in changes["quotas"]}
        row.quota_windows = {window: start for window, start in (row.quota_windows or {}).items() if window in kept}
    for name, value in changes.items():
        setattr(row, name, value)
    row.updated_by = actor_id
    await db.flush()
    return await _key_with_usage(db, row)


async def rotate_key(db: AsyncSession, tenant_id: str, actor_id: str, key_id: str, body: GatewayKeyRotate) -> dict[str, Any]:
    """Give the key a new secret. Its id, name, scope, limits, usage and logs stay."""
    row = await _owned_key(db, tenant_id, key_id)
    if row.status == "revoked":
        raise GatewayConflict("A revoked key cannot be rotated")
    now = datetime.now(UTC)
    issued = reissue_key(row.id)
    # Only the secret just replaced gets the grace period; one replaced earlier stops working now.
    row.previous_secret_hash = row.secret_hash if body.grace_period_seconds > 0 else None
    row.previous_secret_expires_at = now + timedelta(seconds=body.grace_period_seconds) if body.grace_period_seconds > 0 else None
    row.secret_hash = issued.secret_hash
    row.rotated_at = now
    row.updated_by = actor_id
    await db.flush()
    # Like creation, the only place the new plaintext leaves the process.
    return {**await _key_with_usage(db, row), "key": issued.plaintext}


async def revoke_key(db: AsyncSession, tenant_id: str, actor_id: str, key_id: str) -> dict[str, Any]:
    row = await _owned_key(db, tenant_id, key_id)
    row.status = "revoked"
    row.previous_secret_hash = None
    row.previous_secret_expires_at = None
    row.updated_by = actor_id
    await db.flush()
    return await _key_with_usage(db, row)


# --- overview ----------------------------------------------------------------

# The key under which a bucket sums every model outside the window's busiest five.
OTHER_MODELS = "other"


def public_base_url(config: ModelGatewayConfig) -> str | None:
    """Where callers reach the data plane, when the server can tell."""
    if config.public_base_url.strip():
        return config.public_base_url.strip().rstrip("/")
    if config.host.strip() in _WILDCARD_HOSTS:
        return None
    host = f"[{config.host}]" if ":" in config.host else config.host
    return f"http://{host}:{config.http_port}/v1"


async def data_plane_status(config: ModelGatewayConfig, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """``up`` when the data plane answers its health check from this host."""
    host = "127.0.0.1" if config.host.strip() in _WILDCARD_HOSTS else config.host
    host = f"[{host}]" if ":" in host else host
    try:
        async with httpx.AsyncClient(transport=transport, timeout=_HEALTH_TIMEOUT_SECONDS) as client:
            response = await client.get(f"http://{host}:{config.http_port}/healthz")
    except httpx.HTTPError:
        return "down"
    return "up" if response.status_code == 200 else "down"


def _window(days: int, now: datetime) -> tuple[str, datetime, datetime]:
    """Bucket size and the bucket-aligned start of a window ending now (UTC)."""
    if days == 1:
        return "hour", now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23), now
    return "day", now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1), now


def _zero(expression: Any) -> Any:
    return func.coalesce(func.sum(expression), 0)


async def _usage_from_logs(db: AsyncSession, tenant_id: str, bucket: str, start: datetime, end: datetime) -> dict[str, Any]:
    """Totals, per-bucket sums and the busiest models and keys of a window, read from the request logs."""
    log = GatewayRequestLog
    in_window = and_(log.tenant_id == tenant_id, log.started_at >= start, log.started_at < end)
    failures = _zero(cast(case((_failed(), 1), else_=0), Integer))
    totals = (
        await db.execute(
            select(
                func.count(),
                failures,
                _zero(log.prompt_tokens),
                _zero(log.completion_tokens),
                _zero(log.total_tokens),
                _zero(cast(case((log.usage_source == "unavailable", 1), else_=0), Integer)),
                _zero(log.cost),
            ).where(in_window)
        )
    ).one()
    # Buckets are UTC, independent of the database session time zone.
    truncated = func.date_trunc(bucket, func.timezone("UTC", log.started_at))
    buckets = {
        row[0].replace(tzinfo=UTC): row[1:]
        for row in (
            await db.execute(
                select(truncated, func.count(), failures, _zero(log.total_tokens), _zero(log.cost), _zero(log.prompt_tokens), _zero(log.completion_tokens)).where(in_window).group_by(truncated)
            )
        ).all()
    }
    by_model: dict[datetime, dict[str, tuple[int, int, float]]] = {}
    for row in (await db.execute(select(truncated, log.upstream_model_id, func.count(), _zero(log.total_tokens), _zero(log.cost)).where(in_window).group_by(truncated, log.upstream_model_id))).all():
        by_model.setdefault(row[0].replace(tzinfo=UTC), {})[row[1] or ""] = (int(row[2]), int(row[3]), float(row[4]))
    ranking = (_zero(log.total_tokens).desc(), func.count().desc())
    models = (
        await db.execute(
            select(log.upstream_model_id, func.max(log.upstream_model_name), func.count(), _zero(log.total_tokens), _zero(log.cost))
            .where(in_window, log.upstream_model_id.is_not(None))
            .group_by(log.upstream_model_id)
            .order_by(*ranking)
            .limit(5)
        )
    ).all()
    keys = (
        await db.execute(select(log.key_id, func.max(log.key_name), func.count(), _zero(log.total_tokens), _zero(log.cost)).where(in_window).group_by(log.key_id).order_by(*ranking).limit(5))
    ).all()
    previous = await db.scalar(select(func.count()).select_from(log).where(log.tenant_id == tenant_id, log.started_at >= start - (end - start), log.started_at < start))
    return {"totals": totals, "buckets": buckets, "by_model": by_model, "models": models, "keys": keys, "previous": previous}


async def _usage_from_days(db: AsyncSession, tenant_id: str, start: datetime, days: int) -> dict[str, Any]:
    """The same figures for a window of whole UTC days, read from the daily sums."""
    day = GatewayDailyUsage
    in_window = and_(day.tenant_id == tenant_id, day.date >= start.date())
    totals = (
        await db.execute(
            select(
                _zero(day.api_requests),
                _zero(day.failed_requests),
                _zero(day.prompt_tokens),
                _zero(day.completion_tokens),
                _zero(day.total_tokens),
                _zero(day.usage_unknown_requests),
                _zero(day.spend),
            ).where(in_window)
        )
    ).one()
    buckets = {
        datetime.combine(row[0], datetime.min.time(), tzinfo=UTC): row[1:]
        for row in (
            await db.execute(
                select(day.date, _zero(day.api_requests), _zero(day.failed_requests), _zero(day.total_tokens), _zero(day.spend), _zero(day.prompt_tokens), _zero(day.completion_tokens))
                .where(in_window)
                .group_by(day.date)
            )
        ).all()
    }
    by_model: dict[datetime, dict[str, tuple[int, int, float]]] = {}
    for row in (await db.execute(select(day.date, day.model_id, _zero(day.api_requests), _zero(day.total_tokens), _zero(day.spend)).where(in_window).group_by(day.date, day.model_id))).all():
        by_model.setdefault(datetime.combine(row[0], datetime.min.time(), tzinfo=UTC), {})[row[1]] = (int(row[2]), int(row[3]), float(row[4]))
    ranking = (_zero(day.total_tokens).desc(), _zero(day.api_requests).desc())
    models = (
        await db.execute(
            select(day.model_id, func.max(day.model_name), _zero(day.api_requests), _zero(day.total_tokens), _zero(day.spend))
            .where(in_window, day.model_id != "")
            .group_by(day.model_id)
            .order_by(*ranking)
            .limit(5)
        )
    ).all()
    keys = (
        await db.execute(
            select(day.key_id, func.max(day.key_name), _zero(day.api_requests), _zero(day.total_tokens), _zero(day.spend)).where(in_window).group_by(day.key_id).order_by(*ranking).limit(5)
        )
    ).all()
    # The window before this one: the same number of whole days.
    previous = await db.scalar(select(_zero(day.api_requests)).where(day.tenant_id == tenant_id, day.date >= start.date() - timedelta(days=days), day.date < start.date()))
    return {"totals": totals, "buckets": buckets, "by_model": by_model, "models": models, "keys": keys, "previous": previous}


def _milliseconds(value: Any) -> int | None:
    return round(float(value)) if value is not None else None


async def _latency(db: AsyncSession, in_window: Any, bucket: str) -> tuple[tuple[int | None, int | None], dict[datetime, dict[str, int | None]]]:
    """How long answered calls took: the window's median and p95, and the same per bucket with the first-token median.

    Failed calls are left out: a refusal returns in milliseconds and would
    make a slow upstream look fast. The daily sums keep no percentiles, so
    every window reads the request logs, as far back as they are retained.
    A live transcription is left out as well: it lasts as long as somebody
    speaks, which says nothing about how fast its upstream is.
    """
    log = GatewayRequestLog
    answered = and_(in_window, ~_failed(), log.endpoint != catalog.REALTIME)
    p50 = func.percentile_cont(0.5).within_group(log.duration_ms)
    p95 = func.percentile_cont(0.95).within_group(log.duration_ms)
    first_token = func.percentile_cont(0.5).within_group(log.first_token_ms).filter(and_(log.stream.is_(True), log.first_token_ms.is_not(None)))
    window = (await db.execute(select(p50, p95).where(answered))).one()
    truncated = func.date_trunc(bucket, func.timezone("UTC", log.started_at))
    rows = (await db.execute(select(truncated, p50, p95, first_token).where(answered).group_by(truncated))).all()
    return (_milliseconds(window[0]), _milliseconds(window[1])), {
        row[0].replace(tzinfo=UTC): {"p50_ms": _milliseconds(row[1]), "p95_ms": _milliseconds(row[2]), "first_token_p50_ms": _milliseconds(row[3])} for row in rows
    }


async def overview(db: AsyncSession, tenant_id: str, *, days: int, config: ModelGatewayConfig, data_plane: str, now: datetime | None = None) -> dict[str, Any]:
    if days not in OVERVIEW_DAYS:
        raise ValueError(f"days must be one of {', '.join(map(str, OVERVIEW_DAYS))}")
    now = now or datetime.now(UTC)
    bucket, start, end = _window(days, now)
    log = GatewayRequestLog
    in_window = and_(log.tenant_id == tenant_id, log.started_at >= start, log.started_at < end)
    failed = _failed()

    # Day windows are whole UTC days and come from the daily sums; the 24-hour window needs hours.
    usage = await _usage_from_days(db, tenant_id, start, days) if bucket == "day" else await _usage_from_logs(db, tenant_id, bucket, start, end)
    requests, errors, prompt_tokens, completion_tokens, total_tokens, usage_unknown, spend = usage["totals"]
    p50 = await db.scalar(select(func.percentile_cont(0.5).within_group(log.first_token_ms).filter(and_(log.stream.is_(True), log.first_token_ms.is_not(None)))).where(in_window))

    code = func.coalesce(log.error_code, log.error_type)
    errors_by_code = (
        await db.execute(
            select(log.status_code, code, func.count().label("count")).where(in_window, failed).group_by(log.status_code, code).order_by(func.count().desc(), log.status_code, code).limit(6)
        )
    ).all()

    (duration_p50, duration_p95), latency = await _latency(db, in_window, bucket)
    # The charts split each bucket by the window's busiest models; every other model is one remainder.
    ranked = [model_id for model_id, *_ in usage["models"]]
    step = timedelta(hours=1) if bucket == "hour" else timedelta(days=1)
    series, cursor, any_other = [], start, False
    while cursor < end:
        bucket_requests, bucket_errors, bucket_tokens, bucket_spend, bucket_prompt, bucket_completion = usage["buckets"].get(cursor, (0, 0, 0, 0, 0, 0))
        split: dict[str, dict[str, Any]] = {}
        other = [0, 0, 0.0]
        for model_id, (model_requests, tokens, model_spend) in usage["by_model"].get(cursor, {}).items():
            if model_id in ranked:
                split[model_id] = {"requests": model_requests, "total_tokens": tokens, "spend": model_spend}
            else:
                other = [other[0] + model_requests, other[1] + tokens, other[2] + model_spend]
        if other[0]:
            any_other = True
            split[OTHER_MODELS] = {"requests": other[0], "total_tokens": other[1], "spend": other[2]}
        series.append(
            {
                "start": cursor.isoformat(),
                "requests": int(bucket_requests),
                "errors": int(bucket_errors),
                "total_tokens": int(bucket_tokens),
                "prompt_tokens": int(bucket_prompt),
                "completion_tokens": int(bucket_completion),
                "spend": float(bucket_spend),
                "models": split,
                "latency": latency.get(cursor),
            }
        )
        cursor += step

    directory = await load_directory(db, tenant_id)
    top_models = []
    for model_id, upstream_name, model_requests, tokens, model_spend in usage["models"]:
        model = directory.model(model_id)
        top_models.append(
            {
                "model_id": model_id,
                "name": model.call_name if model else upstream_name,
                "provider": model.provider if model else None,
                "requests": int(model_requests),
                "total_tokens": int(tokens),
                "spend": float(model_spend),
            }
        )
    top_keys = [
        {"key_id": key_id, "key_name": key_name, "requests": int(key_requests), "total_tokens": int(tokens), "spend": float(key_spend)}
        for key_id, key_name, key_requests, tokens, key_spend in usage["keys"]
    ]
    recent_errors = (await db.scalars(select(log).where(log.tenant_id == tenant_id, failed).order_by(log.started_at.desc(), log.id).limit(5))).all()

    callable_models = [model for model in directory.models if model.state == CALLABLE]
    active_keys = await db.scalar(
        select(func.count()).select_from(GatewayKey).where(GatewayKey.tenant_id == tenant_id, GatewayKey.status == "active", or_(GatewayKey.expires_at.is_(None), GatewayKey.expires_at > now))
    )
    return {
        "base_url": public_base_url(config),
        "listen_port": config.http_port,
        "data_plane": data_plane,
        "counts": {"providers": len({model.provider for model in callable_models}), "callable_models": len(callable_models), "active_keys": int(active_keys or 0)},
        "window": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
        "totals": {
            "requests": int(requests),
            "errors": int(errors),
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "total_tokens": int(total_tokens),
            "usage_unknown": int(usage_unknown),
            # USD; calls of models without a price add nothing.
            "spend": float(spend),
            "first_token_p50_ms": round(float(p50)) if p50 is not None else None,
            # Of answered calls; None when the window has none.
            "duration_p50_ms": duration_p50,
            "duration_p95_ms": duration_p95,
        },
        "previous_requests": int(usage["previous"] or 0),
        "errors_by_code": [{"status_code": int(status), "code": error_code, "count": int(count)} for status, error_code, count in errors_by_code],
        "bucket": bucket,
        "series": series,
        # The keys of each bucket's ``models``, in drawing order.
        "series_models": [{"model_id": model["model_id"], "name": model["name"], "provider": model["provider"]} for model in top_models]
        + ([{"model_id": OTHER_MODELS, "name": None, "provider": None}] if any_other else []),
        "top_models": top_models,
        "top_keys": top_keys,
        "recent_errors": [_log_view(row) for row in recent_errors],
    }


# --- logs and usage ----------------------------------------------------------


def _failed() -> Any:
    return or_(GatewayRequestLog.error_type.is_not(None), GatewayRequestLog.status_code >= 400)


def _log_filters(
    tenant_id: str,
    *,
    key_id: str | None,
    model: str | None,
    end_user: str | None,
    outcome: str | None,
    start: datetime | None,
    end: datetime | None,
    status_code: int | None = None,
    client: str | None = None,
    session_id: str | None = None,
) -> list[Any]:
    filters: list[Any] = [GatewayRequestLog.tenant_id == tenant_id]
    if client:
        filters.append(GatewayRequestLog.client == client)
    if session_id:
        filters.append(GatewayRequestLog.session_id == session_id)
    if key_id:
        filters.append(GatewayRequestLog.key_id == key_id)
    if model:
        filters.append(GatewayRequestLog.model == model)
    if end_user:
        filters.append(GatewayRequestLog.end_user == end_user)
    if outcome == "error":
        filters.append(_failed())
    elif outcome == "success":
        filters.append(and_(GatewayRequestLog.error_type.is_(None), GatewayRequestLog.status_code < 400))
    if status_code is not None:
        filters.append(GatewayRequestLog.status_code == status_code)
    if start is not None:
        filters.append(GatewayRequestLog.started_at >= start)
    if end is not None:
        filters.append(GatewayRequestLog.started_at < end)
    return filters


def _log_view(row: GatewayRequestLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "key_id": row.key_id,
        "key_name": row.key_name,
        "model": row.model,
        "gateway_model_id": row.gateway_model_id,
        "upstream_model_id": row.upstream_model_id,
        "upstream_model_name": row.upstream_model_name,
        "endpoint": row.endpoint,
        "stream": row.stream,
        "status_code": row.status_code,
        "error_type": row.error_type,
        "error_code": row.error_code,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "total_tokens": row.total_tokens,
        "cache_read_input_tokens": row.cache_read_input_tokens,
        "cost": float(row.cost) if row.cost is not None else None,
        "usage_details": row.usage_details,
        "attempts": row.attempts,
        "usage_source": row.usage_source,
        "started_at": _iso(row.started_at),
        "first_token_ms": row.first_token_ms,
        "duration_ms": row.duration_ms,
        "end_user": row.end_user,
        "client_ip": row.client_ip,
        "tags": row.tags,
        "client": row.client,
        "client_version": row.client_version,
        "session_id": row.session_id,
    }


async def query_logs(
    db: AsyncSession,
    tenant_id: str,
    *,
    page: int,
    page_size: int,
    key_id: str | None = None,
    model: str | None = None,
    end_user: str | None = None,
    outcome: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    status_code: int | None = None,
    client: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    filters = _log_filters(tenant_id, key_id=key_id, model=model, end_user=end_user, outcome=outcome, start=start, end=end, status_code=status_code, client=client, session_id=session_id)
    total = await db.scalar(select(func.count()).select_from(GatewayRequestLog).where(*filters))
    rows = (await db.scalars(select(GatewayRequestLog).where(*filters).order_by(GatewayRequestLog.started_at.desc(), GatewayRequestLog.id).limit(page_size).offset((page - 1) * page_size))).all()
    return {"items": [_log_view(row) for row in rows], "total": int(total or 0), "page": page, "page_size": page_size}


async def query_sessions(
    db: AsyncSession,
    tenant_id: str,
    *,
    page: int,
    page_size: int,
    key_id: str | None = None,
    client: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict[str, Any]:
    """The sessions of coding agents: one row for each session a client named, the latest active first.

    A session is in the window when one of its calls is, and its numbers
    cover its calls in the window. Token sums count the calls whose usage is
    known, as everywhere else. A session is one client's run with one key.
    """
    log = GatewayRequestLog
    filters = [*_log_filters(tenant_id, key_id=key_id, model=None, end_user=None, outcome=None, start=start, end=end, client=client), log.session_id.is_not(None)]
    last = func.max(log.started_at)
    sessions = (
        select(
            log.session_id.label("session_id"),
            log.key_id.label("key_id"),
            func.max(log.key_name).label("key_name"),
            func.max(log.client).label("client"),
            func.max(log.client_version).label("client_version"),
            func.min(log.started_at).label("started_at"),
            last.label("last_at"),
            func.count().label("requests"),
            func.coalesce(func.sum(cast(case((_failed(), 1), else_=0), Integer)), 0).label("errors"),
            func.coalesce(func.sum(log.prompt_tokens), 0).label("prompt_tokens"),
            func.coalesce(func.sum(log.completion_tokens), 0).label("completion_tokens"),
            func.coalesce(func.sum(log.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(log.cache_read_input_tokens), 0).label("cache_read_input_tokens"),
            func.sum(log.cost).label("cost"),
            func.coalesce(func.sum(log.duration_ms), 0).label("duration_ms"),
            # The models that answered; a call refused before any was chosen names none.
            func.array_remove(func.array_agg(func.distinct(log.upstream_model_name)), None).label("models"),
        )
        .where(*filters)
        .group_by(log.session_id, log.key_id)
    )
    total = await db.scalar(select(func.count()).select_from(sessions.subquery()))
    rows = (await db.execute(sessions.order_by(last.desc(), log.session_id, log.key_id).limit(page_size).offset((page - 1) * page_size))).mappings().all()
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["started_at"], item["last_at"] = _iso(item["started_at"]), _iso(item["last_at"])
        item["cost"] = float(item["cost"]) if item["cost"] is not None else None
        item["models"] = sorted(item["models"] or [])
        for name in ("requests", "errors", "prompt_tokens", "completion_tokens", "total_tokens", "cache_read_input_tokens", "duration_ms"):
            item[name] = int(item[name])
        items.append(item)
    return {"items": items, "total": int(total or 0), "page": page, "page_size": page_size}


async def usage_summary(
    db: AsyncSession,
    tenant_id: str,
    *,
    group_by: str,
    start: datetime,
    end: datetime,
    key_id: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    """Aggregate request logs. Token sums cover only calls whose usage is known;
    ``usage_unknown`` says how many calls are missing from those sums."""
    if group_by not in USAGE_GROUPS:
        raise ValueError(f"group_by must be one of {', '.join(USAGE_GROUPS)}")
    log = GatewayRequestLog
    if group_by == "key":
        group: list[Any] = [log.key_id]
        labels: list[Any] = [log.key_id.label("key_id"), func.max(log.key_name).label("key_name")]
    elif group_by == "model":
        group, labels = [log.model], [log.model.label("model")]
    elif group_by == "end_user":
        group, labels = [log.end_user], [log.end_user.label("end_user")]
    else:
        # Days are UTC days, independent of the database session time zone.
        day = func.date_trunc("day", func.timezone("UTC", log.started_at))
        group, labels = [day], [day.label("day")]
    query = (
        select(
            *labels,
            func.count().label("requests"),
            func.coalesce(func.sum(cast(case((_failed(), 1), else_=0), Integer)), 0).label("errors"),
            func.coalesce(func.sum(log.prompt_tokens), 0).label("prompt_tokens"),
            func.coalesce(func.sum(log.completion_tokens), 0).label("completion_tokens"),
            func.coalesce(func.sum(log.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(cast(case((log.usage_source == "unavailable", 1), else_=0), Integer)), 0).label("usage_unknown"),
        )
        .where(*_log_filters(tenant_id, key_id=key_id, model=model, end_user=None, outcome=None, start=start, end=end))
        .group_by(*group)
        .order_by(*group)
    )
    summary: list[dict[str, Any]] = []
    for row in (await db.execute(query)).mappings().all():
        item = dict(row)
        if "day" in item:
            item["day"] = item["day"].date().isoformat() if item["day"] is not None else None
        for name in ("requests", "errors", "prompt_tokens", "completion_tokens", "total_tokens", "usage_unknown"):
            item[name] = int(item[name])
        summary.append(item)
    return summary
