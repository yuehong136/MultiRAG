"""What the data plane needs from persistence, and its SQL implementation.

The relay depends on the ``GatewayStore`` protocol only, so its behaviour is
testable without a database. Sessions here are short: none is held while an
upstream call or a stream is in progress.
"""

import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import GatewayDailyUsage, GatewayImportedCredential, GatewayKey, GatewayModelHealth, GatewayRequestLog, GatewaySetting, Tenant, VideoJob
from api.model_gateway import errors, web_search
from api.model_gateway.catalog import IMAGE_GENERATION, VIDEO_GENERATION, ModelUnavailable, UpstreamTarget, endpoint_path, endpoints_of, resolve_upstream
from api.model_gateway.directory import CALLABLE, load_directory, model_endpoints, supports_vision
from api.model_gateway.health import HealthResult, HealthTarget
from api.model_gateway.keys import import_lookup_digest, parse_key_id, verify_key
from api.model_gateway.limits import IMAGE_USD, NANO_USD, NO_LIMITS, QUOTA_UNITS, QUOTA_WINDOWS, TOKENS, Limits, Quota, QuotaUse, nano_usd
from api.model_gateway.pricing import CUSTOM, ModelPrice, default_table, resolve_price
from api.model_gateway.usage import UNAVAILABLE, Usage

# last_used_at is a hint for operators, not an audit trail: refresh it rarely.
_LAST_USED_REFRESH = timedelta(minutes=5)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True, slots=True)
class Caller:
    """The authenticated key. Identity is ``key_id``; name and tags are metadata."""

    key_id: str
    tenant_id: str
    key_name: str
    allow_all_models: bool
    allowed_model_ids: frozenset[str] = frozenset()
    allowed_instance_ids: frozenset[str] = frozenset()
    tags: dict[str, Any] | None = None
    limits: Limits = NO_LIMITS
    quotas: tuple[Quota, ...] = ()
    async_ledger: bool = False

    def may_use(self, model_id: str, instance_id: str) -> bool:
        return self.allow_all_models or model_id in self.allowed_model_ids or instance_id in self.allowed_instance_ids


@dataclass(frozen=True, slots=True)
class PublicModel:
    name: str
    created: int
    # What it can do here (``chat``, ``embedding``), and whether it reads images.
    endpoints: tuple[str, ...] = ("chat",)
    vision: bool = False
    # What a client's model picker shows and plans by; unknown stays empty rather than guessed.
    provider: str = ""
    description: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    reasoning: bool = False
    # The name its service knows it by, for clients that carry facts about well-known models themselves.
    upstream_name: str = ""
    # The paths it is called on, and the day its provider stops serving it; ``None`` when no day is known.
    paths: tuple[str, ...] = ()
    shutdown_date: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    """A registered model a request may call; ``name`` is its call name."""

    model_id: str
    name: str
    model_type: str
    upstream: UpstreamTarget
    limits: Limits = NO_LIMITS
    # What a token of this model costs; ``None`` when nobody priced it.
    price: ModelPrice | None = None
    # Routing among the deployments of the requested name.
    weight: int = 1
    order: int | None = None
    # The connection it is registered under; tells deployments of one provider apart.
    instance_name: str = ""


@dataclass(frozen=True, slots=True)
class Attempt:
    """One upstream call of a request, or a deployment its own limit kept it from."""

    model_id: str
    model_name: str
    provider: str
    instance_name: str
    status_code: int
    error_code: str | None
    duration_ms: int

    def view(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "model_name": self.model_name,
            "provider": self.provider,
            "instance_name": self.instance_name,
            "status_code": self.status_code,
            "error_code": self.error_code,
            "duration_ms": self.duration_ms,
        }


@dataclass(slots=True)
class RequestLogEntry:
    """Facts about one call, filled in as the request progresses."""

    id: str
    tenant_id: str
    key_id: str
    key_name: str
    endpoint: str
    started_at: datetime
    tags: dict[str, Any] | None = None
    model: str | None = None
    upstream_model_id: str | None = None
    upstream_model_name: str | None = None
    stream: bool = False
    status_code: int = 500
    error_type: str | None = None
    error_code: str | None = None
    usage: Usage = field(default=UNAVAILABLE)
    first_token_ms: int | None = None
    duration_ms: int = 0
    end_user: str | None = None
    client_ip: str | None = None
    # What made the call and the session it belongs to, as the caller's headers say.
    client: str | None = None
    client_version: str | None = None
    session_id: str | None = None
    # What the request itself says that the answer does not, kept with the usage details: the images an edit was given,
    # the size of a recording.
    given: dict[str, Any] | None = None
    # The price in force for this call; not stored, only the resulting cost is.
    price: ModelPrice | None = None
    # Deployments tried before the one that answered, then that one.
    attempts: list[Attempt] = field(default_factory=list)
    # Only trusted adapters set these fields. Native image costs can be unknown even
    # when the general price table happens to have an entry for the same name.
    reported_cost: Decimal | None = None
    native_image: bool = False

    @property
    def failed(self) -> bool:
        return self.error_type is not None or self.status_code >= 400

    @property
    def cost(self) -> Decimal | None:
        base = self.base_cost
        tool = self.usage.hosted_image_cost
        if base is None:
            return tool
        return base if tool is None else base + tool

    @property
    def image_cost(self) -> Decimal | None:
        """The image portion of cost, never the text model fee on a Responses call."""
        return self.base_cost if self.endpoint in ("images.generations", "images.edits") else self.usage.hosted_image_cost

    @property
    def base_cost(self) -> Decimal | None:
        """USD for this call; ``None`` without a price or without usage."""
        if self.native_image or self.reported_cost is not None:
            if self.price is None or self.price.source != CUSTOM:
                return self.reported_cost
            if self.usage.prompt_tokens is None or self.usage.completion_tokens is None:
                return None
        if self.price is None:
            return None
        usage = self.usage
        return self.price.cost(
            usage.prompt_tokens,
            usage.completion_tokens,
            usage.cache_read_tokens,
            usage.cache_write_tokens,
            input_image_tokens=usage.input_image_tokens,
            output_image_tokens=usage.output_image_tokens,
            input_images=usage.input_images,
            generated_images=usage.generated_images,
            image_pixels=usage.image_pixels,
            layer_decomposition=usage.layer_decomposition,
            input_audio_tokens=usage.input_audio_tokens,
            audio_seconds=usage.audio_seconds,
            output_audio_tokens=usage.output_audio_tokens,
            characters=usage.characters,
        )


def logged_budget_nano_usd() -> ColumnElement[Decimal]:
    """Read each debit as settled. Older logs have only the ten-place USD amount."""
    return func.coalesce(GatewayRequestLog.budget_nano_usd, func.round(GatewayRequestLog.cost * NANO_USD, 0))


def daily_usage_upsert(entry: RequestLogEntry) -> Any:
    """Add one call to its UTC day's row; the row is created by the first call of the bucket."""
    usage, cost = entry.usage, entry.cost
    added = {
        "prompt_tokens": usage.prompt_tokens or 0,
        "completion_tokens": usage.completion_tokens or 0,
        "cache_read_input_tokens": usage.cache_read_tokens or 0,
        "total_tokens": usage.total_tokens or 0,
        "spend": cost if cost is not None else Decimal(0),
        "budget_nano_usd": nano_usd(cost) or 0,
        "image_spend": entry.image_cost or Decimal(0),
        "api_requests": 1,
        "successful_requests": 0 if entry.failed else 1,
        "failed_requests": 1 if entry.failed else 0,
        "usage_unknown_requests": int(usage.source == "unavailable" or ("image_generation" in (usage.details or {}) and usage.hosted_image_cost is None)),
        "total_response_time_ms": entry.duration_ms,
    }
    statement = insert(GatewayDailyUsage).values(
        id=uuid.uuid4().hex,
        tenant_id=entry.tenant_id,
        date=entry.started_at.astimezone(UTC).date(),
        key_id=entry.key_id,
        key_name=entry.key_name,
        model_id=entry.upstream_model_id or "",
        model_name=entry.upstream_model_name,
        endpoint=entry.endpoint,
        **added,
    )
    table = GatewayDailyUsage.__table__.c
    return statement.on_conflict_do_update(
        constraint="uq_gateway_daily_usage_bucket",
        set_={
            **{name: table[name] + statement.excluded[name] for name in added},
            # Names are the latest snapshot; a refused call has no model name to offer.
            "key_name": statement.excluded.key_name,
            "model_name": func.coalesce(statement.excluded.model_name, table.model_name),
            "update_date": statement.excluded.update_date,
            "update_time": statement.excluded.update_time,
        },
    )


@dataclass(frozen=True, slots=True)
class KeyUsage:
    """The calls of one key over a period, as its holder may see them."""

    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_input_tokens: int = 0
    total_tokens: int = 0
    cost: Decimal = Decimal(0)

    def view(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "total_tokens": self.total_tokens,
            "cost": float(self.cost),
        }


@runtime_checkable
class GatewayStore(Protocol):
    async def authenticate(self, authorization: str | None) -> Caller: ...

    async def visible_models(self, caller: Caller) -> list[PublicModel]: ...

    async def resolve_deployments(self, caller: Caller, name: str, model_type: str) -> list[ResolvedModel]:
        """The models that may serve this call to ``name``; never empty."""
        ...

    async def record(self, entry: RequestLogEntry) -> None: ...

    async def quota_used_since(self, key_id: str, unit: str, since: datetime) -> int:
        """What the key's calls added up to since ``since``: tokens, or for ``usd`` their cost in billionths of a dollar."""
        ...

    async def usage_since(self, key_id: str, since: datetime) -> KeyUsage:
        """What the key's calls have added up to since ``since``, a UTC midnight."""
        ...

    async def open_quota_window(self, key_id: str, window: str, span: timedelta, now: datetime) -> datetime:
        """When the key's rolling window that holds ``now`` opened; one that has closed, or never opened, opens now."""
        ...

    async def quota_uses(self, caller: Caller, now: datetime) -> list[QuotaUse]:
        """Where each of the key's quotas stands. Nothing is opened: a rolling window that is not open counts as unused."""
        ...

    async def search_settings(self, caller: Caller) -> web_search.SearchSettings | None:
        """The search service the key's owner set up for web searches the gateway runs; ``None`` when there is none."""
        ...


def quotas_of(stored: Any) -> tuple[Quota, ...]:
    """A key's stored quotas, shortest window first and tokens before money; what is not a quota is left out.

    Stored, a budget is in dollars (``{"window", "unit": "usd", "limit": 50}``); here it is counted in billionths.
    """
    found: dict[tuple[str, str], Quota] = {}
    for item in stored or []:
        if not isinstance(item, dict) or item.get("window") not in QUOTA_WINDOWS or item.get("unit") not in QUOTA_UNITS:
            continue
        stated, unit = item.get("limit"), item["unit"]
        limit = 0
        if isinstance(stated, int) and not isinstance(stated, bool):
            limit = stated if unit == TOKENS else nano_usd(stated) or 0
        elif isinstance(stated, float) and unit != TOKENS:
            limit = nano_usd(stated) or 0
        if limit > 0 and (unit != IMAGE_USD or item["window"] == "day"):
            found[(item["window"], unit)] = Quota(limit=limit, window=item["window"], unit=unit)
    return tuple(found[(window, unit)] for window in QUOTA_WINDOWS for unit in QUOTA_UNITS if (window, unit) in found)


def window_opened(stored: Any, window: str, span: timedelta, now: datetime) -> datetime | None:
    """When the rolling window that holds ``now`` opened, from a key's stored window starts; ``None`` when none is open."""
    text = stored.get(window) if isinstance(stored, dict) else None
    try:
        start = datetime.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        return None
    return start if start is not None and start.tzinfo is not None and start <= now < start + span else None


# No call lasts as long as this; it bounds how far back a call that ended in a window may have started.
_LONGEST_CALL = timedelta(hours=6)


def ended_since(since: datetime) -> tuple[Any, Any]:
    """What picks the request logs of the calls that ended at or after ``since``.

    This is how a rolling window is read back from the logs. Tokens are counted
    when a call ends, and the call that opens a window arrived a moment before
    the window did: read by when calls started, it would be left out of the
    window it opened.
    """
    ended = GatewayRequestLog.started_at + func.make_interval(0, 0, 0, 0, 0, 0, GatewayRequestLog.duration_ms / 1000.0)
    return GatewayRequestLog.started_at >= since - _LONGEST_CALL, ended >= since


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


class SqlGatewayStore:
    """``GatewayStore`` backed by the application's async session factory."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def authenticate(self, authorization: str | None) -> Caller:
        token = bearer_token(authorization)
        presented = token or authorization
        if not presented:
            raise errors.invalid_api_key()
        key_id = parse_key_id(token) if token else None
        query = select(GatewayKey, Tenant.status).join(Tenant, Tenant.id == GatewayKey.tenant_id)
        if key_id is not None:
            query = query.where(GatewayKey.id == key_id)
        else:
            digest = import_lookup_digest(presented)
            if digest is None:
                raise errors.invalid_api_key()
            query = query.join(GatewayImportedCredential, GatewayImportedCredential.key_id == GatewayKey.id).where(GatewayImportedCredential.digest == digest)
            if token is None:
                query = query.where(GatewayImportedCredential.allow_raw_authorization.is_(True))
        now = datetime.now(UTC)
        async with self._sessions() as db:
            row = (await db.execute(query)).first()
            if row is None:
                raise errors.invalid_api_key()
            key, tenant_status = row[0], row[1]
            accepted = [key.secret_hash]
            if key.previous_secret_hash and key.previous_secret_expires_at and key.previous_secret_expires_at > now:
                accepted.append(key.previous_secret_hash)
            # An indexed spelling proves possession. Its original credential must still be current or in grace.
            if key_id is None:
                valid = key.import_digest in accepted
            else:
                valid = any(verify_key(presented, digest) for digest in accepted)
            if not valid:
                raise errors.invalid_api_key()
            # The secret is proven from here on, so the reason may be specific.
            if key.status != "active" or tenant_status != "1":
                raise errors.api_key_disabled()
            if key.expires_at is not None and key.expires_at <= now:
                raise errors.api_key_expired()
            if key.last_used_at is None or now - key.last_used_at >= _LAST_USED_REFRESH:
                await db.execute(update(GatewayKey).where(GatewayKey.id == key.id).values(last_used_at=now))
                await db.commit()
            # An asynchronous charge may settle on a different worker after its HTTP slot was
            # released. Only keys with such charges need a ledger check in addition to the limiter.
            quotas = quotas_of(key.quotas)
            async_ledger = False
            if any(quota.unit != IMAGE_USD for quota in quotas):
                settled = select(VideoJob.id).where(VideoJob.scope == "gateway", VideoJob.tenant_id == key.tenant_id, VideoJob.owner_id == key.id, VideoJob.settled_at.is_not(None)).limit(1)
                async_ledger = await db.scalar(settled) is not None
            return Caller(
                key_id=key.id,
                tenant_id=key.tenant_id,
                key_name=key.name,
                allow_all_models=bool(key.allow_all_models),
                allowed_model_ids=frozenset(key.allowed_model_ids),
                allowed_instance_ids=frozenset(str(item) for item in key.allowed_instance_ids or []),
                tags=dict(key.tags) if key.tags else None,
                limits=Limits(ipm=key.ipm_limit, rpm=key.rpm_limit, tpm=key.tpm_limit, max_parallel=key.max_parallel_requests),
                quotas=quotas,
                async_ledger=async_ledger,
            )

    async def visible_models(self, caller: Caller) -> list[PublicModel]:
        async with self._sessions() as db:
            directory = await load_directory(db, caller.tenant_id)
        table = default_table()
        listed = []
        for model in directory.models:
            if model.state != CALLABLE or not caller.may_use(model.model_id, model.instance_id):
                continue
            context_window, max_output_tokens = table.limits(model.provider, model.model_name)
            listed.append(
                PublicModel(
                    name=model.call_name,
                    created=model.created // 1000,
                    endpoints=model.servable_types,
                    vision=supports_vision(model, table),
                    provider=model.provider,
                    description=model.description,
                    context_window=context_window,
                    max_output_tokens=max_output_tokens,
                    reasoning=table.supports_reasoning(model.provider, model.model_name),
                    upstream_name=model.model_name,
                    paths=tuple(endpoint_path(name) for name in model_endpoints(model, table)),
                    shutdown_date=table.shutdown_date(model.provider, model.model_name),
                )
            )
        return listed

    async def resolve_deployments(self, caller: Caller, name: str, model_type: str) -> list[ResolvedModel]:
        async with self._sessions() as db:
            # A closed model is as invisible to callers as an unknown name.
            directory = await load_directory(db, caller.tenant_id)
            models = [model for model in directory.deployments(name) if model.enabled]
            if not models:
                # No model answers to this name; the owner may have said which one a name like it stands for.
                routed = directory.route(name)
                models = [model for model in directory.deployments(routed) if model.enabled] if routed is not None else []
            if not models:
                raise errors.model_not_found(name)
            # A key's scope holds for every deployment: a call never leaves the connections it was given.
            models = [model for model in models if caller.may_use(model.model_id, model.instance_id)]
            if not models:
                raise errors.model_not_allowed(name)
            models = [model for model in models if model_type in endpoints_of(model.model_types)]
            if not models:
                raise errors.invalid_request(f"The model '{name}' is not available on this endpoint.", param="model", code="model_endpoint_mismatch")
            deployments = []
            for model in models:
                try:
                    upstream = await resolve_upstream(db, caller.tenant_id, model.model_id, model_type)
                except ModelUnavailable:
                    continue
                price = resolve_price(model.provider, upstream.model_name, model.custom_price)
                deployments.append(
                    ResolvedModel(
                        model_id=model.model_id,
                        name=name,
                        model_type=model_type,
                        upstream=upstream,
                        limits=model.limits,
                        price=price,
                        weight=model.weight,
                        order=model.order,
                        instance_name=model.instance_name,
                    )
                )
            if not deployments:
                raise errors.model_unavailable(name)
            return deployments

    async def open_quota_window(self, key_id: str, window: str, span: timedelta, now: datetime) -> datetime:
        """The start of the key's rolling window, kept on its row so that every process and a restarted one agree.

        The row is locked from the check to the write: of two processes that find the window closed, one opens it.
        """
        async with self._sessions() as db:
            stored = await db.scalar(select(GatewayKey.quota_windows).where(GatewayKey.id == key_id).with_for_update())
            opened = window_opened(stored, window, span, now)
            if opened is not None:
                return opened
            await db.execute(update(GatewayKey).where(GatewayKey.id == key_id).values(quota_windows={**(stored or {}), window: now.isoformat()}))
            await db.commit()
            return now

    async def search_settings(self, caller: Caller) -> web_search.SearchSettings | None:
        async with self._sessions() as db:
            return web_search.settings_of(await db.scalar(select(GatewaySetting.web_search).where(GatewaySetting.tenant_id == caller.tenant_id)))

    async def quota_uses(self, caller: Caller, now: datetime) -> list[QuotaUse]:
        stored: Any = None
        if any(quota.span is not None for quota in caller.quotas):
            async with self._sessions() as db:
                stored = await db.scalar(select(GatewayKey.quota_windows).where(GatewayKey.id == caller.key_id))
        uses = []
        for quota in caller.quotas:
            span = quota.span
            if span is None:
                uses.append(QuotaUse(quota, await self.quota_used_since(caller.key_id, quota.unit, quota.period_start(now)), quota.period_end(now)))
                continue
            opened = window_opened(stored, quota.window, span, now)
            uses.append(QuotaUse(quota, await self.quota_used_since(caller.key_id, quota.unit, opened), opened + span) if opened is not None else QuotaUse(quota, 0, None))
        return uses

    async def quota_used_since(self, key_id: str, unit: str, since: datetime) -> int:
        """What the key has used since ``since``: tokens, or for ``usd`` what its calls cost, in billionths of a dollar.

        Calendar periods start at a UTC midnight, where the daily sums answer
        without reading the logs. Any other instant is the start of a rolling
        window, which is read from the logs: the calls that ended in it.
        """
        since = since.astimezone(UTC)
        if since.timetz() == time(0, tzinfo=UTC):
            daily = GatewayDailyUsage.total_tokens if unit == TOKENS else GatewayDailyUsage.budget_nano_usd
            if unit == IMAGE_USD:
                daily = GatewayDailyUsage.image_spend
            query: Any = select(func.coalesce(func.sum(daily), 0)).where(GatewayDailyUsage.key_id == key_id, GatewayDailyUsage.date >= since.date())
        else:
            if unit == IMAGE_USD:
                raise ValueError("image budgets require UTC midnight")
            logged = GatewayRequestLog.total_tokens if unit == TOKENS else logged_budget_nano_usd()
            query = select(func.coalesce(func.sum(logged), 0)).where(GatewayRequestLog.key_id == key_id, *ended_since(since))
        async with self._sessions() as db:
            used = await db.scalar(query)
        # The separate image budget is checked directly against the daily image spend.
        return (nano_usd(used) or 0) if unit == IMAGE_USD else int(used or 0)

    async def usage_since(self, key_id: str, since: datetime) -> KeyUsage:
        usage = GatewayDailyUsage
        # Keep a fixed result tuple so the token totals and decimal spend retain their types.
        query = select(
            func.coalesce(func.sum(usage.api_requests), 0),
            func.coalesce(func.sum(usage.prompt_tokens), 0),
            func.coalesce(func.sum(usage.completion_tokens), 0),
            func.coalesce(func.sum(usage.cache_read_input_tokens), 0),
            func.coalesce(func.sum(usage.total_tokens), 0),
            func.coalesce(func.sum(usage.spend), Decimal(0)),
        ).where(usage.key_id == key_id, usage.date >= since.astimezone(UTC).date())
        async with self._sessions() as db:
            totals = (await db.execute(query)).one()
        return KeyUsage(int(totals[0]), int(totals[1]), int(totals[2]), int(totals[3]), int(totals[4]), Decimal(totals[5]))

    async def health_targets(self) -> list[HealthTarget]:
        """Every callable model of the owners that have a usable key, with the capability to probe."""
        now = datetime.now(UTC)
        targets: list[HealthTarget] = []
        async with self._sessions() as db:
            has_key = (
                select(GatewayKey.tenant_id)
                .join(Tenant, Tenant.id == GatewayKey.tenant_id)
                .where(GatewayKey.status == "active", Tenant.status == "1", or_(GatewayKey.expires_at.is_(None), GatewayKey.expires_at > now))
                .distinct()
            )
            for tenant_id in (await db.scalars(has_key)).all():
                for model in (await load_directory(db, tenant_id)).models:
                    if model.state != CALLABLE:
                        continue
                    model_type = model.servable_types[0]
                    if model_type in (IMAGE_GENERATION, VIDEO_GENERATION):
                        # The smallest real request to an image model is an image, at an image's price, every round.
                        continue
                    try:
                        upstream = await resolve_upstream(db, tenant_id, model.model_id, model_type)
                    except ModelUnavailable:
                        continue
                    targets.append(HealthTarget(tenant_id=tenant_id, model_id=model.model_id, model_type=model_type, upstream=upstream))
        return targets

    async def record_health(self, results: Sequence[HealthResult]) -> None:
        """Replace each model's latest health check."""
        async with self._sessions() as db:
            for result in results:
                values = {
                    "status": result.status,
                    "status_code": result.status_code,
                    "error_message": result.error_message,
                    "response_time_ms": result.response_time_ms,
                    "checked_at": result.checked_at,
                    "failure_class": result.failure_class,
                    "source": result.source,
                }
                statement = insert(GatewayModelHealth).values(id=uuid.uuid4().hex, tenant_id=result.tenant_id, model_id=result.model_id, **values)
                await db.execute(statement.on_conflict_do_update(constraint="uq_gateway_model_health_tenant_model", set_=values))
            await db.commit()

    async def delete_logs_before(self, cutoff: datetime, limit: int) -> int:
        """Delete up to ``limit`` of the oldest request logs started before ``cutoff``."""
        expired = select(GatewayRequestLog.id).where(GatewayRequestLog.started_at < cutoff).order_by(GatewayRequestLog.started_at).limit(limit)
        async with self._sessions() as db:
            result = await db.execute(delete(GatewayRequestLog).where(GatewayRequestLog.id.in_(expired)))
            await db.commit()
        return int(getattr(result, "rowcount", 0) or 0)

    @property
    def sessions(self) -> SessionFactory:
        return self._sessions

    async def record(self, entry: RequestLogEntry) -> None:
        async with self._sessions() as db:
            await record_in_session(db, entry)
            await db.commit()


async def record_in_session(db: AsyncSession, entry: RequestLogEntry) -> None:
    """Write one usage receipt in the caller's transaction. An asynchronous operation settles atomically."""
    cost = entry.cost
    db.add(
        GatewayRequestLog(
            id=entry.id,
            tenant_id=entry.tenant_id,
            key_id=entry.key_id,
            key_name=entry.key_name,
            model=entry.model,
            upstream_model_id=entry.upstream_model_id,
            upstream_model_name=entry.upstream_model_name,
            endpoint=entry.endpoint,
            stream=entry.stream,
            status_code=entry.status_code,
            error_type=entry.error_type,
            error_code=entry.error_code,
            prompt_tokens=entry.usage.prompt_tokens,
            completion_tokens=entry.usage.completion_tokens,
            total_tokens=entry.usage.total_tokens,
            cache_read_input_tokens=entry.usage.cache_read_tokens,
            cost=cost,
            budget_nano_usd=nano_usd(cost),
            usage_details=entry.usage.details,
            attempts=[attempt.view() for attempt in entry.attempts] if len(entry.attempts) > 1 else None,
            usage_source=entry.usage.source,
            started_at=entry.started_at,
            first_token_ms=entry.first_token_ms,
            duration_ms=entry.duration_ms,
            end_user=entry.end_user,
            client_ip=entry.client_ip,
            tags=entry.tags,
            client=entry.client,
            client_version=entry.client_version,
            session_id=entry.session_id,
        )
    )
    # Same transaction: the daily sums never disagree with the logs.
    await db.execute(daily_usage_upsert(entry))
