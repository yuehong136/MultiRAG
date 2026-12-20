"""Platform image usage. One attempt per provider invocation, no upload, prompt, or output content."""

import asyncio
import logging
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
from api.db.services import seedream
from api.model_gateway import pricing
from api.model_gateway.price_refresh import PriceMapRefresher, refresher_of
from api.model_gateway.pricing import ModelPrice, custom_price, resolve_price
from api.model_gateway.usage import IMAGE_SIZES, Usage, image_usage_from_payload
from common.app_config import get_app_config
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


def prefetch_image_prices() -> PriceMapRefresher | None:
    """The Web API and the standalone gateway each have their own in-memory LiteLLM table."""
    try:
        refresher = refresher_of(get_app_config().model_gateway)
        if refresher:
            refresher.kick()
        return refresher
    except Exception as error:
        # Pricing must not prevent submitting a job or returning a paid result.
        logging.warning("Unable to start image price refresh (%s)", type(error).__name__)
        return None


async def _wait_for_missing_price(name: str) -> None:
    refresher = prefetch_image_prices()
    if refresher is None or not refresher.refreshing:
        return
    if await asyncio.to_thread(resolve_price, "VolcEngine", name) is None:
        # Only a fast, cold invocation can get here. Do not hold a database transaction
        # or cancel the shared download when the grace period elapses.
        await refresher.wait_for_refresh(1.5)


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


def _cost(price: ModelPrice | None, usage: Usage, given: int, *, layers: bool = False) -> Decimal | None:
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
        layer_decomposition=layers,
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
    if provider == "VolcEngine" and reported is not None:
        await _wait_for_missing_price(model_name)
    async with db_models.async_session_factory.begin() as db:
        given = usage.input_images if usage.input_images is not None else input_images
        price = await _price(db, tenant_id, model_id, provider, model_name) if reported is not None else None
        cost = _cost(price, usage, given, layers=operation == "layers")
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
    """Personal and tenant reporting both require an active membership."""


async def _can_manage(db: AsyncSession, tenant_id: str, actor_id: str) -> bool:
    role = await db.scalar(select(UserTenant.role).where(UserTenant.tenant_id == tenant_id, UserTenant.user_id == actor_id, UserTenant.status == "1"))
    if role in {UserTenantRole.OWNER, UserTenantRole.ADMIN}:
        return True
    if role != UserTenantRole.NORMAL:
        raise ImageUsageDenied
    return False


def _quotable() -> ColumnElement[bool]:
    usage = PlatformImageUsage
    return and_(
        usage.cost_usd.is_(None),
        usage.price_source.is_(None),
        usage.outcome == "success",
        usage.provider == "VolcEngine",
        usage.model_name.in_(seedream.MODELS),
    )


def _counters() -> dict[str, ColumnElement[Any]]:
    usage = PlatformImageUsage
    return {
        "requests": func.count(),
        "successful": func.count().filter(usage.outcome == "success"),
        "generated_images": func.sum(usage.generated_images),
        "unknown_costs": func.count().filter(usage.cost_usd.is_(None)),
        "cost_usd": func.sum(usage.cost_usd),
        "quotable": func.count().filter(_quotable()),
    }


def _metrics(values: Mapping[Any, Any], prefix: str = "") -> dict[str, int | float | None]:
    spend = values.get(prefix + "cost_usd")
    return {
        **{name: int(values.get(prefix + name) or 0) for name in ("requests", "successful", "generated_images", "unknown_costs")},
        "cost_usd": float(spend) if spend is not None else None,
    }


_GROUP_KEYS = ("provider", "model_name", "agent_id", "source", "operation")


def _group(row: Mapping[Any, Any]) -> tuple[Any, ...]:
    return tuple(row[field] for field in _GROUP_KEYS)


async def _estimates(db: AsyncSession, filters: list[ColumnElement[bool]], expected: int, items: list[dict[str, Any]]) -> dict[str, Any]:
    """One extra read only for missing Ark prices. Group identical usage and bound client memory."""
    if not expected:
        return {}
    prefetch_image_prices()
    table = await asyncio.to_thread(pricing.default_table)
    usage = PlatformImageUsage
    facts = [
        *(getattr(usage, name) for name in _GROUP_KEYS),
        usage.input_images,
        usage.generated_images,
        usage.usage_details["billable_images"].label("billed"),
        usage.usage_details[IMAGE_SIZES].label("sizes"),
    ]
    query = select(*facts, func.count().label("requests")).where(*filters, _quotable()).group_by(*facts)
    grouped = {_group(item): seedream.Estimate() for item in items}
    total = seedream.Estimate()
    seen = 0
    rows = await db.stream(query.execution_options(yield_per=128))
    async for row in rows.mappings():
        seen += row["requests"]
        quote = seedream.quote(
            table,
            model=row["model_name"],
            operation=row["operation"],
            inputs=row["input_images"],
            outputs=row["generated_images"],
            billed=row["billed"],
            sizes=row["sizes"],
            requests=row["requests"],
        )
        if quote is not None:
            total.add(quote)
            if (group := grouped.get(_group(row))) is not None:
                group.add(quote)
    # A concurrent append between the two reads must not leak into an earlier report.
    if seen != expected:
        return {}
    for item in items:
        item.update(grouped[_group(item)].payload())
    return total.payload()


async def image_edit_usage(db: AsyncSession, draft: db_models.ImageEditDraft) -> dict[str, Any]:
    """Count each ledger attempt once, including superseded attempts but never the source image."""
    await _can_manage(db, draft.tenant_id, draft.owner_id)
    usage, item = PlatformImageUsage, db_models.ImageEditItem
    batches = select(item.batch_id).where(
        item.tenant_id == draft.tenant_id,
        item.owner_id == draft.owner_id,
        item.draft_id == draft.id,
        item.batch_id.is_not(None),
    )
    filters = [
        usage.tenant_id == draft.tenant_id,
        usage.actor_id == draft.owner_id,
        usage.source == "studio",
        usage.run_id.in_(batches),
    ]
    query = select(*(expr.label(name) for name, expr in _counters().items())).where(*filters)
    row = (await db.execute(query)).mappings().one()
    return {"draft_id": draft.id, **_metrics(row), **await _estimates(db, filters, row["quotable"], [])}


async def image_batch_usage(db: AsyncSession, batch: db_models.ImageBatch) -> dict[str, Any]:
    """Read only attempts linked to an already authorized, non-removed personal batch."""
    await _can_manage(db, batch.tenant_id, batch.owner_id)
    usage = PlatformImageUsage
    filters = [
        usage.tenant_id == batch.tenant_id,
        usage.actor_id == batch.owner_id,
        usage.source == batch.source,
        usage.run_id == batch.id,
    ]
    query = select(*(expr.label(name) for name, expr in _counters().items())).where(*filters)
    row = (await db.execute(query)).mappings().one()
    return {"batch_id": batch.id, **_metrics(row), **await _estimates(db, filters, row["quotable"], [])}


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
    can_manage = await _can_manage(db, tenant_id, actor_id)
    if not can_manage and scope == "tenant":
        raise ImageUsageDenied
    since = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    usage = PlatformImageUsage
    dimensions = [getattr(usage, key) for key in _GROUP_KEYS]
    filters = [usage.tenant_id == tenant_id, usage.started_at >= since, usage.started_at < now]
    if scope == "mine":
        filters.append(usage.actor_id == actor_id)
    counters = _counters()
    query = (
        select(
            *dimensions,
            UserCanvas.title.label("agent_name"),
            *(expr.label(name) for name, expr in counters.items()),
            *(func.sum(expr).over().label(f"all_{name}") for name, expr in counters.items()),
            func.count().over().label("groups"),
        )
        .outerjoin(UserCanvas, and_(UserCanvas.id == usage.agent_id, UserCanvas.user_id == tenant_id))
        .where(*filters)
    )
    rows = (await db.execute(query.group_by(*dimensions, UserCanvas.title).order_by(counters["cost_usd"].desc().nulls_last(), counters["requests"].desc(), *dimensions).limit(100))).mappings().all()
    items = [{**{key: row[key] for key in (*_GROUP_KEYS, "agent_name")}, **_metrics(row)} for row in rows]
    estimates = await _estimates(db, filters, int(rows[0]["all_quotable"]), items) if rows else {}
    return {
        "days": days,
        "scope": scope,
        "can_view_tenant": can_manage,
        "totals": {**_metrics(rows[0] if rows else {}, "all_"), **estimates},
        "groups": rows[0]["groups"] if rows else 0,
        "items": items,
    }
