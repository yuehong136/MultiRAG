"""Provider/instance management with tenant ownership and atomic writes."""

import asyncio
import re
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import Field, StrictBool, StrictStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import TenantLangfuse, TenantModel, TenantModelInstance, TenantModelProvider, get_async_db
from api.db.model_contract import (
    MODEL_TYPE_BITS,
    ConnectionCandidate,
    DefaultModelInput,
    DiscoveryInput,
    DropInstancesInput,
    DropModelsInput,
    InstanceInput,
    InstanceModelInput,
    InstanceModelTypesInput,
    InstancePatch,
    ModelID,
    ModelImportInput,
    ModelInput,
    ModelPatch,
    ModelRegistration,
    ProviderInput,
)
from api.db.provider_catalog import model_ranks, provider_order, provider_urls, public_factories, regional_provider
from api.db.services import instance_model_catalog
from api.db.services import model_provider_service as service
from api.db.services.image_capabilities import image_capabilities
from api.db.services.provider_model_resolution import model_records
from api.db.services.provider_verification import ModelVerificationFailed
from api.model_catalog import all_models_router, show_provider_model
from api.utils.api_utils import Principal, async_current_user
from common.asyncio_utils import finish_owned_work
from common.constants import canonical_model_type
from common.token_utils import AgentRunUsage, agent_run_usage
from core.llm import ImageGenerationModel
from core.llm.model_meta import DiscoveryError


class ModelRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def safe_handler(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError as error:
                # FastAPI's default errors include the rejected input, which can
                # contain an entire provider credential envelope.
                response = JSONResponse(
                    status_code=422, content={"code": 422, "message": "Invalid model request", "data": {"errors": [{"loc": list(item["loc"]), "type": item["type"]} for item in error.errors()]}}
                )
            except HTTPException as error:
                if isinstance(error.detail, dict) and "code" in error.detail:
                    response = JSONResponse(status_code=error.status_code, content=error.detail)
                else:
                    raise
            if request.url.path.endswith(("/models/discovery", "/connection", "/tasks", "/model-catalog", "/model-imports")) or (
                request.url.path.endswith("/models") and "supported" in request.query_params
            ):
                response.headers["Cache-Control"] = "no-store"
            return response

        return safe_handler


router = APIRouter(route_class=ModelRoute)
router.include_router(all_models_router, dependencies=[Depends(async_current_user)])


def result(data: Any = None) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


def failure(status: int, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": status, "message": message})


def probe_failure(error: ModelVerificationFailed) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": 400, "message": str(error), "data": {"results": error.results}})


def page(items: list[Any], request: Request) -> dict[str, Any]:
    values = {}
    for name, default, upper in (("page", "1", 2147483647), ("page_size", "100", 100)):
        raw = request.query_params.getlist(name)
        if len(raw) > 1:
            raise failure(422, "Duplicate pagination parameter")
        value = raw[0] if raw else default
        if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > upper:
            raise failure(422, "Invalid pagination parameter")
        values[name] = int(value)
    start = (values["page"] - 1) * values["page_size"]
    return result({"items": items[start : start + values["page_size"]], "total": len(items), **values})


def catalog_page(provider: str, declarations: Sequence[ModelRegistration], request: Request) -> dict[str, Any]:
    ranks = model_ranks()
    items = [{**model.model_dump(), "rank": ranks.get((provider, model.model_name), 500)} for model in declarations]
    return page(sorted(items, key=lambda item: (-item["rank"], item["model_name"])), request)


async def model_owner_name(db: AsyncSession, actor: str, owner: str) -> str:
    try:
        return await service.inventory_owner_name(db, actor, owner)
    except PermissionError:
        raise failure(403, "Permission denied") from None


def listed_model(item: dict[str, Any], owner: str, owner_name: str, ranks: dict[tuple[str, str], int]) -> dict[str, Any]:
    """Use the same public registration shape for writes and subsequent reads."""
    provider, name = item["provider_name"], item["name"]
    item.update(rank=ranks.get((provider, name), 500), tenant_id=owner, tenant_name=owner_name)
    if "image_generation" in item["model_types"]:
        driver = ImageGenerationModel.get(provider)
        item["image_generation"] = image_capabilities(driver, name).describe(driver)
    return item


def flag(request: Request, name: str) -> bool:
    values = request.query_params.getlist(name)
    if len(values) > 1 or (values and values[0] not in {"true", "false"}):
        raise failure(422, "Invalid boolean query parameter")
    return bool(values and values[0] == "true")


@asynccontextmanager
async def inventory_read(db: AsyncSession, owner: str | None, *, instance_id: str | None = None) -> AsyncIterator[None]:
    """Commit repairs only after successful request validation and projection."""
    try:
        repaired = owner is not None and await service.repair_missing_model_types(db, owner, instance_id=instance_id)
        yield
        if repaired:
            await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        raise failure(500, "Model inventory operation failed") from None


async def write(db: AsyncSession, operation: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    try:
        data = await operation()
        await db.commit()
        return result(data)
    except DiscoveryError:
        await db.rollback()
        raise failure(502, "Remote model discovery failed") from None
    except service.ModelConflict as error:
        await db.rollback()
        if error.references:
            raise HTTPException(
                status_code=409,
                detail={"code": 409, "error_code": "MODEL_REFERENCED", "message": str(error), "data": {"references": error.references}},
            ) from None
        raise failure(409, str(error)) from None
    except LookupError:
        await db.rollback()
        raise failure(404, "Requested model resource not found") from None
    except ModelVerificationFailed as error:
        await db.rollback()
        raise probe_failure(error) from None
    except ValueError as error:
        await db.rollback()
        raise failure(400, str(error)) from None
    except IntegrityError:
        await db.rollback()
        raise failure(409, "Model resource already exists or is referenced") from None
    except SQLAlchemyError:
        await db.rollback()
        raise failure(500, "Model resource operation failed") from None


@router.get("/providers")
async def providers(request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    has_instance = select(TenantModelInstance.id).where(TenantModelInstance.provider_id == TenantModelProvider.id).exists()
    query = select(TenantModelProvider, has_instance).where(TenantModelProvider.tenant_id == user.id)
    rows = (await db.execute(query)).all()
    variants = Counter(row.provider_name.lower() for row, _ in rows)
    # A catalog label is a usable selector only for a unique registration.
    # Historical variants must remain separately addressable by exact name.
    labels = {row.id: service.catalog_label(row.provider_name) if variants[row.provider_name.lower()] == 1 else row.provider_name for row, _ in rows}
    configured = {labels[row.id] for row, active in rows if active}
    if flag(request, "available"):
        items = [
            {
                "name": factory["name"],
                "model_types": sorted(service.supported_capabilities(factory["name"])),
                "status": "active",
                **({"url": provider_urls(factory["name"])} if provider_urls(factory["name"]) else {}),
            }
            for factory in public_factories()
        ]
    else:
        known = {factory["name"] for factory in public_factories()}
        stored_types = await service.provider_capabilities_for_owner(db, user.id)
        items = []
        for row, _ in rows:
            label = labels[row.id]
            catalog_types = service.supported_capabilities(label) if label in known else set()
            items.append(
                {
                    "id": row.id,
                    "name": label,
                    "status": row.status,
                    "model_types": sorted(catalog_types | stored_types.get(row.provider_name, set())),
                    **({"url": provider_urls(label)} if provider_urls(label) else {}),
                }
            )
    for item in items:
        item["has_instance"] = item["name"] in configured
    return page(sorted(items, key=lambda item: provider_order(item["name"])), request)


@router.put("/providers")
async def add_provider(body: ProviderInput, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    return await write(db, lambda: service.add_provider(db, user.id, body.provider_name))


@router.get("/providers/{provider_name}", summary="Show a provider by ID or factory name")
async def show_provider(provider_name: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    name = await service.catalog_provider_name(db, user.id, provider_name)
    factory = next((entry for entry in public_factories() if entry["name"] == name), None)
    if factory is None:
        raise failure(404, "Provider not found")
    url = factory.get("url")
    return result({"name": name, "base_url": provider_urls(name) or {"default": url if isinstance(url, str) else ""}, "total_models": len(factory.get("llm", []))})


@router.delete("/providers/{provider_name}")
async def delete_provider(provider_name: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    return await write(db, lambda: service.delete_provider(db, user.id, provider_name))


@router.get("/providers/{provider_name}/models")
async def catalog_models(provider_name: str, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        regions = request.query_params.getlist("region")
        if len(regions) > 1:
            raise failure(422, "Duplicate region parameter")
        name = await service.catalog_provider_name(db, user.id, provider_name)
        region = regions[0] if regions else ""
        return catalog_page(regional_provider(name, region), service.public_catalog(name, region), request)
    except ValueError:
        raise failure(422, "Invalid provider region") from None
    except LookupError:
        raise failure(404, "Provider not found") from None


@router.get("/providers/{provider_name}/models/{model_name:path}")
async def catalog_model(provider_name: str, model_name: str, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> JSONResponse:
    name = await service.catalog_provider_name(db, user.id, provider_name)
    return show_provider_model(name, model_name, request)


@router.get("/providers/{provider_name}/instances")
async def instances(provider_name: str, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        provider = await service.provider_for_owner(db, user.id, provider_name)
    except LookupError:
        raise failure(404, "Provider not found") from None
    rows = (
        await db.scalars(
            select(TenantModelInstance)
            .where(TenantModelInstance.provider_id == provider.id)
            .order_by(TenantModelInstance.create_time.desc().nulls_last(), TenantModelInstance.instance_name, TenantModelInstance.id)
        )
    ).all()
    return page([service.instance_projection(instance, provider) for instance in rows], request)


@router.post("/providers/{provider_name}/models/discovery")
async def discover_models(
    provider_name: str, body: DiscoveryInput, request: Request, response: Response, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    # Validate pagination before any remote call. Credentials belong only in the body.
    if set(request.query_params) - {"page", "page_size"}:
        raise failure(422, "Unexpected discovery query parameter")
    page([], request)
    try:
        name = await service.catalog_provider_name(db, user.id, provider_name)
        await db.rollback()
        return catalog_page(regional_provider(name, body.region), await service.discover_models(name, body), request)
    except LookupError:
        raise failure(404, "Provider not found") from None
    except DiscoveryError as error:
        raise failure(502, str(error)) from None
    except ValueError:
        raise failure(400, "Invalid or unavailable provider model discovery") from None


def _connection_only(request: Request, *, saved: bool) -> bool:
    only = flag(request, "connection_only")
    selectors = request.query_params.getlist("model_id")
    if set(request.query_params) - {"connection_only", "model_id"} or len(selectors) > 1 or (selectors and (not saved or only)):
        raise failure(400, "Invalid connection check parameters")
    return only


@router.post("/providers/{provider_name}/connection")
async def connection(request: Request, provider_name: str, body: ConnectionCandidate, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        if _connection_only(request, saved=False):
            await service.check_connection_only(db, user.id, provider_name, candidate=body)
            return result()
        return result(await service.verify_candidate(db, user.id, provider_name, body))
    except NotImplementedError:
        raise failure(501, "Provider connection check is unsupported") from None
    except ModelVerificationFailed as error:
        raise probe_failure(error) from None
    except LookupError:
        raise failure(404, "Requested model resource not found") from None
    except ValueError as error:
        raise failure(400, str(error)) from None


@router.get("/providers/{provider_name}/instances/{instance_name}", summary="Show an owned instance by ID or name")
async def show_instance(provider_name: str, instance_name: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        provider, instance = await service.instance_for_owner(db, user.id, provider_name, instance_name)
    except LookupError:
        raise failure(404, "Instance not found") from None
    return result(service.instance_projection(instance, provider))


@router.get("/providers/{provider_name}/instances/{instance_name}/tasks")
async def list_provider_tasks(provider_name: str, instance_name: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        return result(await service.list_provider_tasks(db, user.id, provider_name, instance_name))
    except LookupError:
        raise failure(404, "Instance not found") from None
    except NotImplementedError:
        raise failure(501, "Provider does not support listing tasks") from None
    except service.ProviderTaskError:
        raise failure(502, "Could not retrieve provider tasks") from None
    except ValueError:
        raise failure(400, "Invalid or inactive provider instance") from None


@router.get("/providers/{provider_name}/instances/{instance_name}/connection")
async def instance_connection(
    request: Request, provider_name: str, instance_name: str, model_id: ModelID | None = None, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any]:
    try:
        if _connection_only(request, saved=True):
            await service.check_connection_only(db, user.id, provider_name, instance_name=instance_name)
            return result()
        verified = await service.verify_instance(db, user.id, provider_name, instance_name, model_id)
        await db.commit()
        return result(verified)
    except NotImplementedError:
        raise failure(501, "Provider connection check is unsupported") from None
    except service.ModelProbeFailure as error:
        await db.commit()
        raise failure(400, str(error)) from None
    except service.ModelConflict as error:
        raise failure(409, str(error)) from None
    except LookupError:
        raise failure(404, "Requested model resource not found") from None
    except ValueError as error:
        raise failure(400, str(error)) from None


@router.post("/providers/{provider_name}/instances")
async def create_instance(provider_name: str, body: InstanceInput, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    return await write(db, lambda: service.create_instance(db, user.id, provider_name, body))


@router.put("/providers/{provider_name}/instances/{instance_name}")
async def patch_instance(provider_name: str, instance_name: str, body: InstancePatch, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    return await write(db, lambda: service.patch_instance(db, user.id, provider_name, instance_name, body))


@router.delete("/providers/{provider_name}/instances")
async def delete_instances(provider_name: str, body: DropInstancesInput, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    return await write(db, lambda: service.delete_instances(db, user.id, provider_name, body.instances))


async def _read_instance_catalog(db: AsyncSession, owner: str, provider: str, instance_id: str, *, remote: bool) -> instance_model_catalog.Catalog:
    try:
        catalog, _, _ = await instance_model_catalog.read_catalog(db, owner, provider, instance_id, remote=remote)
        return catalog
    except service.ModelConflict as error:
        raise failure(409, str(error)) from None
    except LookupError:
        raise failure(404, "Catalog or connection not found") from None
    except DiscoveryError:
        raise failure(502, "Remote model discovery failed") from None
    except ValueError:
        raise failure(400, "Invalid or unavailable model catalog") from None


@router.get("/providers/{provider_name}/instances/{instance_id}/model-catalog")
@router.post("/providers/{provider_name}/instances/{instance_id}/model-catalog")
async def instance_catalog(
    provider_name: str, instance_id: ModelID, request: Request, body: ModelInput | None = None, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any]:
    """GET checks presets only. POST explicitly includes discovery with saved credentials."""
    if request.query_params:
        raise failure(422, "Unexpected catalog parameter")
    catalog = await _read_instance_catalog(db, user.id, provider_name, instance_id, remote=request.method == "POST")
    return result(catalog.public())


@router.post("/providers/{provider_name}/instances/{instance_id}/model-imports")
async def import_instance_models(
    provider_name: str, instance_id: ModelID, body: ModelImportInput, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any]:
    if request.query_params:
        raise failure(422, "Unexpected import parameter")
    return await write(db, lambda: instance_model_catalog.import_models(db, user.id, provider_name, instance_id, body))


@router.get("/providers/{provider_name}/instances/{instance_name}/models")
async def instance_models(provider_name: str, instance_name: str, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        _provider, instance = await service.instance_for_owner(db, user.id, provider_name, instance_name)
    except LookupError:
        raise failure(404, "Instance not found") from None
    if flag(request, "supported"):
        region = service.instance_projection(instance, _provider)["region"]
        label = service.catalog_label(_provider.provider_name)
        if label == "NVIDIA":
            if request.query_params.keys() - {"supported", "page", "page_size"}:
                raise failure(422, "Unexpected catalog parameter")
            # Reject invalid pagination before an external call. Discovery
            # releases the transaction and rechecks IDs and revision on return.
            page([], request)
            catalog = await _read_instance_catalog(db, user.id, _provider.id, instance.id, remote=True)
            return catalog_page(regional_provider(label, region), catalog.items, request)
        return catalog_page(regional_provider(label, region), service.catalog(label, region), request)
    ranks = model_ranks()
    owner_name = await model_owner_name(db, user.id, user.id)
    async with inventory_read(db, user.id, instance_id=instance.id):
        return page(
            [listed_model(service.model_projection(*row), user.id, owner_name, ranks) for row in await service.models_for_owner(db, user.id) if row[1].id == instance.id and row[0].model_type], request
        )


@router.put("/providers/{provider_name}/instances/{instance_name}/models")
async def update_instance_models(
    provider_name: str, instance_name: str, body: InstanceModelTypesInput, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any]:
    return await write(db, lambda: service.update_instance_models(db, user.id, provider_name, instance_name, body))


@router.post("/providers/{provider_name}/instances/{instance_name}/models")
async def add_model(provider_name: str, instance_name: str, body: InstanceModelInput, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    async def operation() -> dict[str, Any]:
        owner_name = await model_owner_name(db, user.id, user.id)
        item = await service.add_model(db, user.id, provider_name, instance_name, body.registration())
        return listed_model(item, user.id, owner_name, model_ranks())

    return await write(db, operation)


@router.patch("/providers/{provider_name}/instances/{instance_name}/models/{model_name:path}")
async def patch_model(
    provider_name: str, instance_name: str, model_name: str, body: ModelPatch, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any]:
    async def operation() -> dict[str, Any]:
        owner = await service.lock_owner(db, user.id)
        _, instance = await service.instance_for_owner(db, user.id, provider_name, instance_name)
        query = model_records().where(TenantModel.instance_id == instance.id, TenantModel.model_name == model_name)
        if body.model_id:
            query = query.where(TenantModel.id == body.model_id)
        row = (await db.execute(query)).one_or_none()
        if row is None:
            raise LookupError("Model not found")
        model, _, provider = row
        service.validate_options(provider.provider_name, body.model_type or model.model_types, body.extra or {})
        if body.model_type is not None:
            service.validate_video_model(provider.provider_name, model.model_name, body.model_type)
        if body.status is not None:
            model.status = body.status
        if body.model_type is not None:
            mask = sum(MODEL_TYPE_BITS[name] for name in body.model_type)
            if model.model_type != mask:
                model.model_type = mask
                model.extra = {**model.extra, "verify": "unknown"}
        if body.max_tokens is not None or body.extra:
            metadata = dict(model.extra)
            if body.extra:
                if provider.provider_name == "SoMark" and any(metadata.get(key) != value for key, value in body.extra.items()):
                    metadata["verify"] = "unknown"
                metadata.update(body.extra.items())
            if body.max_tokens is not None:
                metadata["max_tokens"] = body.max_tokens
            model.extra = metadata
        await db.flush()
        return listed_model(service.model_projection(*row), user.id, owner.name or "", model_ranks())

    return await write(db, operation)


class InstanceChat(ModelInput):
    message: StrictStr = Field(min_length=1)
    stream: StrictBool = False
    thinking: StrictBool = False


@router.post("/providers/{provider_name}/instances/{instance_name}/models/{model_name:path}", response_model=None)
async def chat_to_model(
    provider_name: str, instance_name: str, model_name: str, body: InstanceChat, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any] | StreamingResponse:
    from api.db.services.llm_service import LLMBundle, llm_bundle_scope
    from api.db.services.tenant_llm_service import PreparedTenantLLM

    if not body.message.strip():
        raise failure(422, "A message is required")
    try:
        config = await service.instance_chat_config(db, user.id, provider_name, instance_name, model_name)
    except LookupError:
        raise failure(404, "Requested chat model not found") from None
    keys = await db.get(TenantLangfuse, user.id)
    prepared = PreparedTenantLLM(user.id, config, (keys.public_key, keys.secret_key, keys.host) if keys else None)
    await db.rollback()

    history = [{"role": "user", "content": body.message}]
    options = {"temperature": 0.9}

    async def stream() -> AsyncIterator[str]:
        from api.db.services.dialog_service import _stream_with_think_delta

        try:
            async with llm_bundle_scope():
                bundle = await finish_owned_work(asyncio.to_thread(LLMBundle.from_prepared, prepared))
                chunks = bundle.async_chat_streamly_delta("", history, options, thinking=body.thinking)
                events = _stream_with_think_delta(chunks, min_tokens=0)
                try:
                    async for kind, text, state in events:
                        if kind != "text" or state.in_think:
                            continue
                        if "**ERROR**" in text:
                            raise RuntimeError("Model rejected the message")
                        # SSE continuation lines must stay inside the same event.
                        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\ndata: ")
                        yield f"data: [MESSAGE]{text}\n\n"
                finally:
                    for iterator in (events, chunks):
                        if hasattr(iterator, "aclose"):
                            await iterator.aclose()
            yield "data: [DONE]\n\n"
        except Exception:
            yield "data: [ERROR]Model chat failed\n\n"

    if body.stream:
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    # The model instance can be shared. Limit accounting to this call and
    # restore the enclosing run even on provider failure or cancellation.
    local = AgentRunUsage(tenant_id=user.id, session_id=None, user_id=user.id)
    token = agent_run_usage.set(local)
    try:
        async with llm_bundle_scope():
            bundle = await finish_owned_work(asyncio.to_thread(LLMBundle.from_prepared, prepared))
            answer = await bundle.async_chat("", history, options, thinking=body.thinking)
        if not answer or "**ERROR**" in answer:
            raise RuntimeError("Model rejected the message")
    except Exception:
        raise failure(502, "Model chat failed") from None
    finally:
        agent_run_usage.reset(token)
        usage = local.snapshot()
        calls = usage.pop("calls")
        if calls and (parent := agent_run_usage.get()) is not None:
            parent.record(usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"], calls=calls)
    return result({"answer": answer, "reasoning_content": "", **({"usage": usage} if calls else {})})


@router.delete("/providers/{provider_name}/instances/{instance_name}/models")
async def delete_models(provider_name: str, instance_name: str, body: DropModelsInput, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    async def operation() -> None:
        await service.lock_owner(db, user.id)
        _, instance = await service.instance_for_owner(db, user.id, provider_name, instance_name)
        query = model_records().where(TenantModel.instance_id == instance.id, TenantModel.model_name.in_(body.model_name))
        rows = [(row[0], row[1], row[2]) for row in (await db.execute(query)).all()]
        if {model.model_name for model, _, _ in rows} != set(body.model_name):
            raise LookupError("Model not found")
        await service.delete_models(db, rows)

    return await write(db, operation)


@router.get("/models/default")
async def default_models(request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        async with inventory_read(db, user.id):
            return result(await service.defaults_for_owner(db, user.id, include_builtin=flag(request, "include_builtin")))
    except LookupError:
        raise failure(404, "Tenant not found") from None


@router.patch("/models/default")
async def set_default(body: DefaultModelInput, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    return await write(db, lambda: service.set_default(db, user.id, body.model_type, body.model_id, model_provider=body.model_provider, model_instance=body.model_instance, model_name=body.model_name))


@router.get("/models")
async def models(request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    active = flag(request, "active")
    capabilities = [canonical_model_type(kind) for kind in request.query_params.getlist("model_type")]
    if len(capabilities) > 1 or (capabilities and capabilities[0] not in MODEL_TYPE_BITS):
        raise failure(422, "Invalid model capability")
    owners = request.query_params.getlist("owner_tenant_id")
    if len(owners) > 1 or (owners and not owners[0].strip()):
        raise failure(422, "Invalid owner tenant")
    owner = owners[0] if owners else user.id
    owner_name = await model_owner_name(db, user.id, owner)
    active = active or owner != user.id
    ranks = model_ranks()
    # Shared inventories are strictly read-only. Rows without any known
    # capability are not valid selections, but stay available for correction.
    async with inventory_read(db, user.id if owner == user.id else None):
        items = [listed_model(service.model_projection(*row), owner, owner_name, ranks) for row in await service.models_for_owner(db, owner) if row[0].model_type]
        return page([item for item in items if (not active or item["effective_status"] == "active") and (not capabilities or capabilities[0] in item["model_types"])], request)
