"""Parse task detail for an authenticated provider instance."""

from typing import Any

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps.restful_apis.provider_api import ModelRoute, failure, result
from api.db.db_models import get_async_db
from api.db.services import model_provider_service as service
from api.utils.api_utils import Principal, async_current_user

router = APIRouter(route_class=ModelRoute)


@router.get("/providers/{provider_name}/instances/{instance_name}/tasks/{task_id}")
async def show_provider_task(
    provider_name: str, instance_name: str, task_id: str, response: Response, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return result(await service.provider_task(db, user.id, provider_name, instance_name, task_id))
    except LookupError:
        raise failure(404, "Instance not found") from None
    except NotImplementedError:
        raise failure(501, "Provider does not support task results") from None
    except service.ProviderTaskError:
        raise failure(502, "Could not retrieve provider task") from None
    except ValueError:
        raise failure(400, "Invalid task or inactive provider instance") from None
