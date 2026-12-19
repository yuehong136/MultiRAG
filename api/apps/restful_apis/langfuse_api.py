"""RESTful Langfuse credential endpoints mounted under ``/api/v1``."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps.services import langfuse_api_service
from api.db.db_models import get_async_db
from api.utils.api_utils import async_current_tenant_id, get_error_data_result, get_json_result
from common.constants import RetCode


class LangfuseRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                # FastAPI validation errors may include the submitted keys.
                return get_error_data_result(retmsg="Invalid Langfuse credentials")

        return handle


router = APIRouter(route_class=LangfuseRoute)


class LangfuseKeysRequest(BaseModel):
    secret_key: str
    public_key: str
    host: str


@router.post("/langfuse/api-key", summary="设置 Langfuse API 密钥")
@router.put("/langfuse/api-key", summary="更新 Langfuse API 密钥")
async def set_api_key(
    request: LangfuseKeysRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Any:
    try:
        credentials = await langfuse_api_service.set_credentials(
            db,
            tenant_id,
            request.secret_key,
            request.public_key,
            request.host,
        )
        return get_json_result(data=credentials)
    except langfuse_api_service.LangfuseCredentialError as exc:
        return get_error_data_result(retmsg=str(exc))
    except Exception:
        await db.rollback()
        return get_error_data_result(retcode=RetCode.SERVER_ERROR, retmsg="Unable to update Langfuse credentials")


@router.get("/langfuse/api-key", summary="获取 Langfuse API 密钥")
async def get_api_key(
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Any:
    try:
        credentials = await langfuse_api_service.get_credentials(db, tenant_id)
        return get_json_result(data=credentials)
    except langfuse_api_service.LangfuseCredentialError as exc:
        configured = not isinstance(exc, langfuse_api_service.LangfuseNotConfigured)
        return JSONResponse({"code": RetCode.DATA_ERROR, "message": str(exc), "data": {"configured": configured}})
    except langfuse_api_service.LangfuseRemoteError:
        return JSONResponse({"code": RetCode.SERVER_ERROR, "message": "Unable to verify Langfuse project", "data": {"configured": True}})
    except Exception:
        return get_error_data_result(retcode=RetCode.SERVER_ERROR, retmsg="Unable to read Langfuse credentials")


@router.delete("/langfuse/api-key", summary="删除 Langfuse API 密钥")
async def delete_api_key(
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Any:
    try:
        return get_json_result(data=await langfuse_api_service.delete_credentials(db, tenant_id))
    except langfuse_api_service.LangfuseCredentialError as exc:
        return get_error_data_result(retmsg=str(exc))
    except Exception:
        await db.rollback()
        return get_error_data_result(retcode=RetCode.SERVER_ERROR, retmsg="Unable to update Langfuse credentials")
