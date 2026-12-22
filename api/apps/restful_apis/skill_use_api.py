"""Session-bound discovery and disclosure. Skill bodies never grant tool execution."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response

from api.apps.deps import get_storage
from api.apps.restful_apis.skill_api import DB, SkillRoute, success
from api.db.services.studio_store import Actor
from api.identity.principal import AuthenticationSource, Principal
from api.skills import discovery, resolve
from api.skills.schemas import SkillError
from api.skills.usage import Inspect, Search
from api.utils.api_utils import async_current_user


async def owner(user: Principal = Depends(async_current_user)) -> Actor:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION:
        raise SkillError(403, "INTERACTIVE_LOGIN_REQUIRED", "Open a personal session")
    return Actor(user.tenant_id, user.platform_user_id)


Interactive = Annotated[Actor, Depends(owner)]


class UseRoute(SkillRoute):
    protocol_header = False

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def private(request: Request) -> Response:
            result = await original(request)
            result.headers["Cache-Control"] = "private, no-store"
            return result

        return private


router = APIRouter(prefix="/skill-use", route_class=UseRoute)
Objects = Annotated[Any, Depends(get_storage)]


@router.get("/options")
async def options(actor: Interactive, db: DB) -> Response:
    return success(await discovery.options(db, actor))


@router.post("/discover")
async def discover(body: Search, actor: Interactive, db: DB, storage: Objects) -> Response:
    return success(await discovery.discover(db, actor, body, storage))


@router.post("/preview")
async def preview(body: Inspect, actor: Interactive, db: DB, storage: Objects) -> Response:
    return success((await resolve.inspect(db, actor, body, storage)).preview(body.host))
