"""Platform image usage. One attempt per provider invocation, no upload, prompt, or output content."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import UserTenantRole, db_models
from api.db.db_models import GatewayModelSetting, PlatformImageUsage, UserCanvas, UserTenant
from api.model_gateway.pricing import ModelPrice, custom_price, resolve_price
from api.model_gateway.usage import IMAGE_SIZES, Usage, image_usage_from_payload
from common.image_pricing import native_image_cost
from common.image_providers import MODELS
from core.llm.image_generation import ImageResult


@dataclass(frozen=True, slots=True)
class ImageUsageContext:
    """Set by the server-side caller. Anonymous executions must not inherit the file owner's identity."""

    actor_id: str | None
    source: Literal["agent", "chat", "studio", "probe", "other"]
    agent_id: str | None = None
    run_id: str | None = None
    tool_call_id: str | None = None


async def _price(db: AsyncSession, tenant_id: str, model_id: str | None, provider: str, name: str) -> ModelPrice | None:
    custom = None
    if model_id is not None:
        setting = await db.scalar(select(GatewayModelSetting).where(GatewayModelSetting.tenant_id == tenant_id, GatewayModelSetting.model_id == model_id))
        if setting is not None:
            custom = custom_price(setting.input_cost_per_token, setting.output_cost_per_token, setting.cache_read_input_token_cost)
    if MODELS.get(provider) == name:
        return custom
    # The first access may read the packaged LiteLLM price map from disk.
    return await asyncio.to_thread(resolve_price, provider, name, custom)


def _cost(price: ModelPrice | None, usage: Usage, given: int) -> Decimal | None:
    if price is None:
        return None
    # A token-priced request with only a total or a partial breakdown has no reliable dollar amount.
    if price.images is None and (usage.prompt_tokens is None or usage.completion_tokens is None):
        return None
    return price.cost(
        usage.prompt_tokens,
        usage.completion_tokens,
        input_image_tokens=usage.input_image_tokens,
        output_image_tokens=usage.output_image_tokens,
        input_images=given,
        generated_images=usage.generated_images,
        image_pixels=usage.image_pixels,
    )


def _image_usage(result: ImageResult) -> Usage:
    # A provider may report more billed outputs than were delivered. Keep both counts independently.
    return image_usage_from_payload({"usage": result.usage, "data": [{"size": image.details.get("size")} for image in result.images]})


def _details(usage: Usage) -> dict[str, Any]:
    # Never persist arbitrary keys from the driver, including nested *_details or text extracted from layers.
    values = {
        "input_tokens": usage.prompt_tokens,
        "output_tokens": usage.completion_tokens,
        "input_image_tokens": usage.input_image_tokens,
        "output_image_tokens": usage.output_image_tokens,
        "billable_images": usage.generated_images,
        "image_sizes": (usage.details or {}).get(IMAGE_SIZES),
    }
    return {key: value for key, value in values.items() if value is not None}


async def record_image_usage(
    *,
    attempt_id: str,
    tenant_id: str,
    model_id: str | None,
    model_name: str,
    provider: str,
    context: ImageUsageContext,
    started_at: datetime,
    duration_ms: int,
    operation: str,
    input_images: int,
    outcome: str,
    result: ImageResult | None,
    base_url: str | None = None,
    settled_usage: dict[str, Any] | None = None,
) -> None:
    """Persist the attempt in its own short transaction, even when the caller later fails to save its files."""
    if db_models.async_session_factory is None:
        raise RuntimeError("Platform image usage requires an async database session")
    reported: dict[str, Any] | None
    if settled_usage is not None:
        # BFL has already settled the job before the delivery URL is downloaded.
        if result is not None or provider != "BFL" or model_name != MODELS["BFL"]:
            raise ValueError("Only a settled FLUX operation may supply usage without a result.")
        usage = image_usage_from_payload({"usage": settled_usage})
        generated = usage.generated_images or 0
        reported = settled_usage
    else:
        usage = _image_usage(result) if result else Usage()
        generated = len(result.images) if result else 0
        reported = result.usage if result else None
    async with db_models.async_session_factory.begin() as db:
        given = usage.input_images if usage.input_images is not None else input_images
        price = await _price(db, tenant_id, model_id, provider, model_name) if reported is not None else None
        cost = _cost(price, usage, given)
        source = price.source if price else None
        details = _details(usage)
        if reported is not None and price is None and MODELS.get(provider) == model_name:
            cost = native_image_cost(provider, model_name, reported, base_url=base_url)
            if cost is not None:
                source = {"BFL": "bfl_credits", "Gemini": "gemini_standard", "Tongyi-Qianwen": "wan_sg"}[provider]
                if provider == "BFL":
                    details["credits"] = reported["cost"]
        statement = insert(PlatformImageUsage).values(
            id=attempt_id,
            tenant_id=tenant_id,
            actor_id=context.actor_id,
            agent_id=context.agent_id,
            run_id=context.run_id,
            tool_call_id=context.tool_call_id,
            source=context.source,
            operation=operation,
            model_id=model_id,
            provider=provider,
            model_name=model_name,
            started_at=started_at,
            duration_ms=duration_ms,
            outcome=outcome,
            input_images=given,
            generated_images=generated,
            total_tokens=usage.total_tokens,
            usage_details=details,
            cost_usd=cost,
            price_source=source,
        )
        await db.execute(statement.on_conflict_do_nothing(index_elements=[PlatformImageUsage.id]))


class ImageUsageDenied(PermissionError):
    """Tenant-wide reporting requires an active owner or administrator membership."""


def _metrics(values: Mapping[Any, Any], prefix: str = "") -> dict[str, int | float | None]:
    spend = values.get(prefix + "cost_usd")
    return {
        **{name: int(values.get(prefix + name) or 0) for name in ("requests", "successful", "generated_images", "unknown_costs")},
        "cost_usd": float(spend) if spend is not None else None,
    }


async def image_usage_summary(
    db: AsyncSession,
    *,
    tenant_id: str,
    actor_id: str,
    days: int,
    scope: Literal["mine", "tenant"],
    now: datetime,
) -> dict[str, Any]:
    """Return the largest groups and complete totals in one snapshot. Never identify other actors."""
    role = await db.scalar(select(UserTenant.role).where(UserTenant.tenant_id == tenant_id, UserTenant.user_id == actor_id, UserTenant.status == "1"))
    can_manage = role in {UserTenantRole.OWNER, UserTenantRole.ADMIN}
    if not can_manage and (scope == "tenant" or role != UserTenantRole.NORMAL):
        raise ImageUsageDenied
    since = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    usage = PlatformImageUsage
    dimensions = [usage.provider, usage.model_name, usage.agent_id, usage.source, usage.operation]
    counters: dict[str, ColumnElement[Any]] = {
        "requests": func.count(),
        "successful": func.count().filter(usage.outcome == "success"),
        "generated_images": func.sum(usage.generated_images),
        "unknown_costs": func.count().filter(usage.cost_usd.is_(None)),
        "cost_usd": func.sum(usage.cost_usd),
    }
    query = (
        select(
            *dimensions,
            UserCanvas.title.label("agent_name"),
            *(expr.label(name) for name, expr in counters.items()),
            *(func.sum(expr).over().label(f"all_{name}") for name, expr in counters.items()),
            func.count().over().label("groups"),
        )
        .outerjoin(UserCanvas, and_(UserCanvas.id == usage.agent_id, UserCanvas.user_id == tenant_id))
        .where(
            usage.tenant_id == tenant_id,
            usage.started_at >= since,
            usage.started_at < now,
        )
    )
    if scope == "mine":
        query = query.where(usage.actor_id == actor_id)
    rows = (await db.execute(query.group_by(*dimensions, UserCanvas.title).order_by(counters["cost_usd"].desc().nulls_last(), counters["requests"].desc(), *dimensions).limit(100))).mappings().all()
    return {
        "days": days,
        "scope": scope,
        "can_view_tenant": can_manage,
        "totals": _metrics(rows[0] if rows else {}, "all_"),
        "groups": rows[0]["groups"] if rows else 0,
        "items": [
            {
                **{key: row[key] for key in ("provider", "model_name", "source", "operation", "agent_id", "agent_name")},
                **_metrics(row),
            }
            for row in rows
        ],
    }
