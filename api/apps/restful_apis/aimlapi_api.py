"""AIMLAPI device authorization. The authenticated client supplies no return URL."""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import Field, StrictStr
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.model_contract import ModelInput
from api.db.services import aimlapi_authorization as authorization
from api.utils.api_utils import Principal, async_current_user


def _error(code: int, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message, "data": None}, status_code=code)


class AuthorizationRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError:
                response = _error(422, "Invalid authorization request")
            except HTTPException as error:
                response = _error(error.status_code, "Authorization required")
            except authorization.GrantRejected:
                response = _error(400, "AIMLAPI authorization rejected")
            except authorization.GrantUnavailable:
                response = _error(500, "AIMLAPI authorization unavailable")
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


router = APIRouter(prefix="/llm/aimlapi/authorize", route_class=AuthorizationRoute)


class StartRequest(ModelInput):
    """No provider configuration is accepted from the client."""


class PollRequest(ModelInput):
    request_id: StrictStr = Field(pattern=r"^[a-zA-Z0-9_-]{1,256}$")


@router.post("/start")
async def start(body: StartRequest, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    await db.rollback()
    return {"code": 0, "message": "success", "data": await authorization.start(user.id)}


@router.post("/poll")
async def poll(body: PollRequest, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> dict[str, Any]:
    await db.rollback()
    return {"code": 0, "message": "success", "data": await authorization.poll(user.id, body.request_id)}
