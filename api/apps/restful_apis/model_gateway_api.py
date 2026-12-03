"""Management API of the model gateway (design: docs/model-gateway/README.md).

The routes require an interactive login: SDK API tokens are refused so that a
calling credential can never mint or change gateway keys. Everything is scoped
to the owner tenant, the same scope the model management routes use.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import User, get_async_db
from api.db.model_contract import ModelID
from api.identity.principal import AuthenticationSource
from api.model_gateway import management
from api.model_gateway.import_keys import import_keys
from api.model_gateway.schemas import CatalogInstancePatch, CatalogModelPatch, GatewayKeyCreate, GatewayKeyImportBatch, GatewayKeyPatch, GatewayKeyRotate, GatewaySettingsPatch, WebSearchTrial
from api.utils.api_utils import Principal, async_current_user
from common.app_config import get_app_config

_DEFAULT_USAGE_WINDOW = timedelta(days=7)


def require_enabled() -> None:
    if not get_app_config().model_gateway.enabled:
        raise HTTPException(status_code=404, detail="Not Found")


def require_manager(user: Principal = Depends(async_current_user)) -> Principal:
    if user.authentication.source is AuthenticationSource.SDK_API_TOKEN:
        raise HTTPException(status_code=403, detail="Model gateway management requires an interactive login")
    return user


router = APIRouter(prefix="/model-gateway", dependencies=[Depends(require_enabled)])


def result(data: Any = None) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


def failure(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": status, "message": message, "data": None})


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def write(db: AsyncSession, operation: Callable[[], Awaitable[Any]]) -> dict[str, Any] | JSONResponse:
    try:
        data = await operation()
        await db.commit()
        return result(data)
    except management.GatewayNotFound:
        await db.rollback()
        return failure(404, "Model gateway resource not found")
    except management.GatewayConflict as error:
        await db.rollback()
        return failure(409, str(error))
    except ValueError as error:
        await db.rollback()
        return failure(400, str(error))
    except IntegrityError:
        await db.rollback()
        return failure(409, "A model gateway resource with this name already exists")
    except SQLAlchemyError:
        await db.rollback()
        return failure(500, "Model gateway operation failed")


@router.get("/catalog", summary="列出全部已登记模型的网关状态与调用名")
async def catalog_view(db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any]:
    return result(await management.catalog_view(db, user.id))


@router.patch("/catalog/models/{model_id}", summary="开放或关闭模型，设置别名、首选和模型级限额", response_model=None)
async def update_catalog_model(model_id: ModelID, body: CatalogModelPatch, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.update_catalog_model(db, user.id, user.id, model_id, body))


@router.patch("/catalog/instances/{instance_id}", summary="开放或关闭一个连接下的全部模型", response_model=None)
async def update_catalog_instance(instance_id: str, body: CatalogInstancePatch, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.update_catalog_instance(db, user.id, user.id, instance_id, body))


@router.patch("/settings", summary="设置新接入模型的默认开放状态、模型名映射和联网搜索服务", response_model=None)
async def update_settings(body: GatewaySettingsPatch, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.update_settings(db, user.id, user.id, body))


@router.post("/settings/web-search/test", summary="用一个搜索服务（已保存或尚未保存）搜一次，返回它给出的结果或失败原因", response_model=None)
async def try_web_search(body: WebSearchTrial, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.try_web_search(db, user.id, body))


@router.get("/overview", summary="接入地址、数据面状态与近期用量概览")
async def overview(days: int = 7, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any]:
    if days not in management.OVERVIEW_DAYS:
        raise HTTPException(status_code=422, detail="days must be one of 1, 7 or 30")
    config = get_app_config().model_gateway
    return result(await management.overview(db, user.id, days=days, config=config, data_plane=await management.data_plane_status(config)))


@router.get("/keys", summary="列出 API Key（不含明文）")
async def list_keys(db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any]:
    return result(await management.list_keys(db, user.id))


@router.post("/keys", summary="创建 API Key；明文只在本次响应中返回", response_model=None)
async def create_key(body: GatewayKeyCreate, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.create_key(db, user.id, user.id, body))


@router.post("/keys/import/{mode}", summary="管理员预览或导入当前租户的 Key 摘要清单", response_model=None)
async def import_gateway_keys(mode: Literal["preview", "apply"], request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> JSONResponse:
    if not await db.scalar(select(User.is_superuser).where(User.id == user.id)):
        raise HTTPException(status_code=403, detail="Key migration requires a platform administrator")
    # Validate before decoding and never include rejected inputs (possibly credentials) in responses.
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 2 * 1024 * 1024:
            return failure(413, "Key manifest exceeds 2 MiB")
        raw.extend(chunk)
    try:
        batch = GatewayKeyImportBatch.model_validate_json(raw)
    except ValidationError as exc:
        first = exc.errors(include_input=False, include_context=False)[0]["loc"]
        row = first[1] + 1 if len(first) > 1 and isinstance(first[1], int) else None
        return failure(422, f"Invalid key manifest at row {row}" if row else "Invalid key manifest")
    if any(item.tenant_id != user.id for item in batch.keys):
        raise HTTPException(status_code=403, detail="Key manifest belongs to another tenant")
    try:
        rows = await import_keys(db, batch, apply=mode == "apply", actor_id=user.id)
        applied = mode == "apply" and all("error" not in row for row in rows)
        if applied:
            await db.commit()
        return JSONResponse(result({"applied": applied, "results": rows}), headers={"Cache-Control": "no-store"})
    except IntegrityError:
        await db.rollback()
        return failure(409, "Concurrent key import conflict. Preview the file again.")
    except SQLAlchemyError:
        await db.rollback()
        return failure(500, "Model gateway import failed")


@router.patch("/keys/{key_id}", summary="修改 API Key 的元数据、可调用范围、有效期或启停状态", response_model=None)
async def update_key(key_id: str, body: GatewayKeyPatch, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.update_key(db, user.id, user.id, key_id, body))


@router.post("/keys/{key_id}/rotate", summary="轮换 API Key：换新密钥，旧密钥在宽限期内仍可用；新密钥只在本次响应返回", response_model=None)
async def rotate_key(key_id: str, body: GatewayKeyRotate, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.rotate_key(db, user.id, user.id, key_id, body))


@router.post("/keys/{key_id}/revoke", summary="撤销 API Key；撤销后不可恢复", response_model=None)
async def revoke_key(key_id: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(require_manager)) -> dict[str, Any] | JSONResponse:
    return await write(db, lambda: management.revoke_key(db, user.id, user.id, key_id))


@router.get("/logs", summary="查询调用记录")
async def query_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    key_id: str | None = Query(None, max_length=32),
    model: str | None = Query(None, max_length=128),
    end_user: str | None = Query(None, max_length=255),
    client: str | None = Query(None, max_length=64),
    session_id: str | None = Query(None, max_length=64),
    outcome: Literal["success", "error"] | None = None,
    status_code: int | None = Query(None, ge=100, le=599),
    start: datetime | None = None,
    end: datetime | None = None,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(require_manager),
) -> dict[str, Any]:
    return result(
        await management.query_logs(
            db,
            user.id,
            page=page,
            page_size=page_size,
            key_id=key_id,
            model=model,
            end_user=end_user,
            client=client,
            session_id=session_id,
            outcome=outcome,
            status_code=status_code,
            start=_utc(start) if start else None,
            end=_utc(end) if end else None,
        )
    )


@router.get("/sessions", summary="按客户端会话汇总调用记录，最近活动的在前")
async def query_sessions(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    key_id: str | None = Query(None, max_length=32),
    client: str | None = Query(None, max_length=64),
    start: datetime | None = None,
    end: datetime | None = None,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(require_manager),
) -> dict[str, Any]:
    return result(
        await management.query_sessions(
            db,
            user.id,
            page=page,
            page_size=page_size,
            key_id=key_id,
            client=client,
            start=_utc(start) if start else None,
            end=_utc(end) if end else None,
        )
    )


@router.get("/usage", summary="按 Key、模型、日期或 end_user 汇总用量")
async def usage_summary(
    group_by: Literal["key", "model", "day", "end_user"] = "key",
    key_id: str | None = Query(None, max_length=32),
    model: str | None = Query(None, max_length=128),
    start: datetime | None = None,
    end: datetime | None = None,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(require_manager),
) -> dict[str, Any]:
    window_end = _utc(end) if end else datetime.now(UTC)
    window_start = _utc(start) if start else window_end - _DEFAULT_USAGE_WINDOW
    items = await management.usage_summary(db, user.id, group_by=group_by, start=window_start, end=window_end, key_id=key_id, model=model)
    return result({"group_by": group_by, "start": window_start.isoformat(), "end": window_end.isoformat(), "items": items})
