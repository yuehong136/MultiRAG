"""Authenticated, non-cacheable account reads for a saved provider instance."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.services.model_provider_service import instance_balance
from api.db.services.provider_balance import BalanceError
from api.utils.api_utils import Principal, async_current_user

router = APIRouter()


@router.get("/providers/{provider_name}/instances/{instance_name}/balance", summary="读取当前租户的供应商实例余额")
async def get_instance_balance(provider_name: str, instance_name: str, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    try:
        if request.query_params or await request.body():
            raise ValueError("Unexpected selector")
        data = await instance_balance(db, user.id, provider_name, instance_name)
        return JSONResponse({"code": 0, "message": "success", "data": data}, headers=headers)
    except LookupError:
        status, message = 404, "Instance not found"
    except NotImplementedError:
        status, message = 501, "Balance lookup is not supported for this provider"
    except BalanceError:
        status, message = 502, "Could not retrieve provider balance"
    except ValueError:
        status, message = 400, "Invalid or inactive provider instance"
    return JSONResponse({"code": status, "message": message}, status_code=status, headers=headers)
