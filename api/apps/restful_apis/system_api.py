"""System RESTful API mounted under ``/api/v1``."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from timeit import default_timer as timer
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.deps import get_doc_store, get_storage
from api.common.exceptions import AdminException
from api.db.db_models import DATABASE_TYPE, APIToken, User, get_async_db, get_pool_status
from api.db.services.api_service import APITokenService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.system_settings_service import SystemSettingsService
from api.db.services.user_service import UserTenantService
from api.identity.principal import AuthenticationSource
from api.system_settings import VariableSet, read_variable_update, reject_legacy_selector
from api.utils.api_utils import Principal, async_current_user, generate_beta_api_token, generate_confirmation_token, get_data_error_result, get_json_result, server_error_response
from api.utils.health_utils import get_oceanbase_status, is_health_result_ok, run_health_checks_async
from common import settings
from common.log_utils import get_log_levels, set_log_level
from common.versions import get_multirag_version
from core.utils.redis_conn import REDIS_CONN

router = APIRouter()


class TokenCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: Annotated[str | None, Field(min_length=1, max_length=20, description="Token名称")] = None
    description: str | None = Field(None, description="Token描述")

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            return None
        return value


def _owner_tenant_id(db: Session, user: Principal) -> str | None:
    tenants = UserTenantService.query(db, user_id=user.id)
    owner = next((tenant for tenant in tenants if tenant.role == "owner"), None)
    return owner.tenant_id if owner else None


@router.get("/system/ping", summary="连通测试")
async def ping():
    return PlainTextResponse("pong")


@router.get("/language", summary="获取后端运行语言")
async def language() -> dict[str, Any]:
    """Identify the parser catalog runtime without requiring a tenant session."""
    return {"code": 0, "message": "success", "data": {"language": "python"}}


@router.get("/system/version", summary="获取版本", response_description="成功获取版本")
async def version() -> Response:
    """
    获取系统当前版本信息。

    概要：返回系统当前版本信息（RESTful 风格端点）。
    返回：
    - dict: 包含系统版本信息的 JSON 结果。
    """
    return get_json_result(data=get_multirag_version())


@router.get("/system/status", summary="获取系统状态", response_description="成功获取系统状态")
async def status(
    user: Principal = Depends(async_current_user),
    db: AsyncSession = Depends(get_async_db),
    doc_store: Any = Depends(get_doc_store),
    storage: Any = Depends(get_storage),
) -> dict[str, Any]:
    res: dict[str, Any] = {}

    st = timer()
    try:
        doc_engine = await asyncio.to_thread(doc_store.health)
        res["doc_engine"] = dict(doc_engine or {})
        res["doc_engine"]["elapsed"] = f"{(timer() - st) * 1000.0:.1f}"
    except Exception as e:
        res["doc_engine"] = {
            "type": "unknown",
            "status": "red",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
            "error": str(e),
        }

    st = timer()
    try:
        health_result = await asyncio.to_thread(storage.health)
        storage_ok = is_health_result_ok(health_result)
        res["storage"] = {
            "storage": settings.STORAGE_IMPL_TYPE.lower(),
            "status": "green" if storage_ok else "red",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
        }
        if not storage_ok:
            res["storage"]["error"] = f"storage health returned unhealthy result: {health_result!r}"
            if isinstance(health_result, dict):
                res["storage"]["health"] = health_result
    except Exception as e:
        res["storage"] = {
            "storage": settings.STORAGE_IMPL_TYPE.lower(),
            "status": "red",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
            "error": str(e),
        }

    st = timer()
    try:
        await db.run_sync(lambda sync_db: KnowledgebaseService.get_by_id(sync_db, "x"))  # TODO(async-phase4)
        res["database"] = {
            "database": DATABASE_TYPE.lower(),
            "status": "green",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
        }
    except Exception as e:
        res["database"] = {
            "database": DATABASE_TYPE.lower(),
            "status": "red",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
            "error": str(e),
        }

    st = timer()
    try:
        pool_status = await asyncio.to_thread(get_pool_status)
        usage_rate = pool_status.get("usage_rate", 0)
        if usage_rate > 90:
            pool_health = "red"
        elif usage_rate > 80:
            pool_health = "yellow"
        else:
            pool_health = "green"
        res["database_pool"] = {
            "status": pool_health,
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
            "pool_size": pool_status.get("pool_size"),
            "checked_out": pool_status.get("checked_out"),
            "checked_in": pool_status.get("checked_in"),
            "overflow": pool_status.get("overflow"),
            "total_connections": pool_status.get("total_connections"),
            "usage_rate": f"{usage_rate}%",
        }
    except Exception as e:
        res["database_pool"] = {
            "status": "red",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
            "error": str(e),
        }

    st = timer()
    try:
        if not await asyncio.to_thread(REDIS_CONN.health):
            raise RuntimeError("Lost connection!")
        res["redis"] = {
            "status": "green",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
        }
    except Exception as e:
        res["redis"] = {
            "status": "red",
            "elapsed": f"{(timer() - st) * 1000.0:.1f}",
            "error": str(e),
        }

    def _load_task_executor_heartbeats() -> dict[str, list[Any]]:
        heartbeats_by_executor: dict[str, list[Any]] = {}
        task_executors = REDIS_CONN.smembers("TASKEXE")
        now = datetime.now().timestamp()
        for task_executor_id in task_executors:
            heartbeats = REDIS_CONN.zrangebyscore(task_executor_id, now - 60 * 30, now)
            heartbeats_by_executor[task_executor_id] = [json.loads(heartbeat) for heartbeat in heartbeats]
        return heartbeats_by_executor

    try:
        res["task_executor_heartbeats"] = await asyncio.to_thread(_load_task_executor_heartbeats)
    except Exception:
        logging.exception("get task executor heartbeats failed!")
        res["task_executor_heartbeats"] = {}

    return get_json_result(data=res)


@router.get("/system/oceanbase/status", summary="获取OceanBase状态")
async def oceanbase_status(user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    try:
        status_info = await asyncio.to_thread(get_oceanbase_status)
        return get_json_result(data=status_info)
    except Exception as e:
        return get_json_result(data={"status": "error", "message": f"Failed to get OceanBase status: {e!s}"})


@router.get("/system/config", summary="获取系统配置")
async def get_config() -> dict[str, Any]:
    return get_json_result(
        data={
            "registerEnabled": settings.REGISTER_ENABLED,
            "disablePasswordLogin": settings.DISABLE_PASSWORD_LOGIN,
        }
    )


@router.get("/system/healthz", summary="健康检查", response_description="返回系统健康状态")
async def healthz(response: Response, db: AsyncSession = Depends(get_async_db)) -> dict[str, Any]:
    """纯异步示范端点：DB 探针走 AsyncSession 全链路，其余组件检查经线程池执行。"""
    result, all_ok = await run_health_checks_async(db)
    response.status_code = 200 if all_ok else 500
    # Probe diagnostics can contain connection details and driver exceptions.
    # Public readiness only exposes component states.
    return {key: value for key, value in result.items() if not key.startswith("_")}


@router.get("/system/keys", summary="获取API访问令牌列表", response_description="成功获取并返回令牌列表")
@router.get("/system/tokens", summary="获取API访问令牌列表", response_description="成功获取并返回令牌列表")
async def token_list(db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> Response:
    try:

        def _list_tokens(s: Session) -> list[dict] | None:
            tenant_id = _owner_tenant_id(s, user)
            if not tenant_id:
                return None

            def visible_tokens() -> list[dict[str, Any]]:
                return [row.to_dict() for row in APITokenService.query(s, tenant_id=tenant_id) if row.source != "search_detail"]

            tokens = visible_tokens()
            missing = [row["token"] for row in tokens if not row.get("beta")]
            if not missing:
                return tokens
            for token in missing:
                APITokenService.filter_update(
                    s,
                    [
                        APIToken.tenant_id == tenant_id,
                        APIToken.token == token,
                        APIToken.source.is_(None) | (APIToken.source != "search_detail"),
                        APIToken.beta.is_(None) | (APIToken.beta == ""),
                    ],
                    {"beta": generate_beta_api_token()},
                )
            # The repair updates modification timestamps. Another request may
            # have won the conditional write, so read its committed values too.
            s.expire_all()
            return visible_tokens()

        tokens = await db.run_sync(_list_tokens)  # TODO(async-phase4)
        if tokens is None:
            return get_data_error_result(retmsg="Tenant not found!")
        return get_json_result(data=tokens)
    except Exception as e:
        return server_error_response(e)


@router.post("/system/keys", summary="创建新访问令牌", response_description="成功创建并返回新令牌")
@router.post("/system/tokens", summary="创建新访问令牌", response_description="成功创建并返回新令牌")
async def new_token(
    request: Annotated[TokenCreateRequest | None, Body()] = None,
    name: Annotated[str | None, Query(min_length=1, max_length=20)] = None,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> Response:
    try:

        def _create_token(s: Session) -> tuple[dict | None, str]:
            tenant_id = _owner_tenant_id(s, user)
            if not tenant_id:
                return None, "Tenant not found!"

            obj = {
                "tenant_id": tenant_id,
                "token": generate_confirmation_token(),
                "beta": generate_beta_api_token(),
                "name": (request.name if request and request.name else name) or "API Token",
                "description": request.description if request else None,
            }

            saved = APITokenService.save(s, **obj)
            if not saved:
                return None, "Fail to new a dialog!"
            # The insert hook sets both timestamp pairs. Keep the public field
            # set while using the values refreshed from the committed record.
            return {key: getattr(saved, key) for key in (*obj, "create_time", "create_date", "update_time", "update_date")}, ""

        obj, err = await db.run_sync(_create_token)  # TODO(async-phase4)
        if obj is None:
            return get_data_error_result(retmsg=err)
        return get_json_result(data=obj)
    except Exception as e:
        return server_error_response(e)


@router.delete("/system/keys/{token}", summary="删除API访问令牌", response_description="成功删除指定的令牌")
@router.delete("/system/tokens/{token}", summary="删除API访问令牌", response_description="成功删除指定的令牌")
async def rm(token: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> Response:
    try:

        def _delete_token(s: Session) -> bool:
            tenant_id = _owner_tenant_id(s, user)
            if not tenant_id:
                return False
            APITokenService.filter_delete(s, [APIToken.tenant_id == tenant_id, APIToken.token == token])
            return True

        deleted = await db.run_sync(_delete_token)  # TODO(async-phase4)
        if not deleted:
            return get_data_error_result(retmsg="Tenant not found!")
        return get_json_result(data=True)
    except Exception as e:
        return server_error_response(e)


async def require_system_admin(user: Principal = Depends(async_current_user), db: AsyncSession = Depends(get_async_db)) -> None:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION or (await db.scalar(select(User.is_superuser).where(User.id == user.id))) is not True:
        raise HTTPException(status_code=403, detail="Administrator required")


@router.get("/system/variables", summary="获取所有系统变量")
@router.get("/system/variables/{var_name:path}", summary="按名称获取系统变量")
async def system_variables(
    var_name: str | None = None,
    _admin: None = Depends(require_system_admin),
    _selector: None = Depends(reject_legacy_selector),
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    try:
        name = SystemSettingsService.decode_name(var_name) if var_name is not None else None
        return get_json_result(data=await SystemSettingsService.read_variables(db, name))
    except AdminException as exc:
        return get_data_error_result(retmsg=exc.message)


@router.put("/system/variables", summary="设置系统变量")
async def set_system_variable(
    _admin: None = Depends(require_system_admin),
    data: VariableSet = Depends(read_variable_update),
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    try:
        await SystemSettingsService.write_variable(db, data.var_name, data.var_value)
        await db.commit()
        return get_json_result()
    except AdminException as exc:
        await db.rollback()
        return get_data_error_result(retmsg=exc.message)
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="System variable update failed") from None


@router.get("/system/environments", summary="获取公开的系统环境配置")
async def system_environments(_admin: None = Depends(require_system_admin)) -> Response:
    return get_json_result(data=SystemSettingsService.environments())


class LogLevelRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    pkg_name: Annotated[str, Field(min_length=1, description='包名 (如 "core.utils.es_conn")')] = "root"
    level: Annotated[str, Field(min_length=1, description="日志级别 (DEBUG, INFO, WARNING, ERROR)")]


@router.get("/system/config/log", summary="获取日志级别")
async def get_logger_levels(_admin: None = Depends(require_system_admin)) -> Response:
    return get_json_result(data=get_log_levels())


@router.put("/system/config/log", summary="设置日志级别")
async def set_logger_level(request: LogLevelRequest, _admin: None = Depends(require_system_admin)) -> Response:
    success = set_log_level(request.pkg_name, request.level)
    if success:
        return get_json_result(data={"pkg_name": request.pkg_name, "level": request.level})
    return get_data_error_result(retmsg=f"Invalid log level: {request.level}")
