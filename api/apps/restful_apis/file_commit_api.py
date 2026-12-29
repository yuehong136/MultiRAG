"""File snapshot HTTP contract shared by Files, Workspaces and Datasets."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from api.apps.deps import get_storage
from api.db.db_models import CompilationVersion, get_async_db
from api.db.services.compilation_service import dataset, public_version
from api.db.services.file_commit_service import CommitError, CreateCommit, FileCommitService, build_tree, diff_trees, public_commit
from api.identity.principal import Principal
from api.utils.api_utils import async_current_user
from api.utils.pagination_utils import PageQuery, PageSizeQuery, parse_pagination


class CommitRoute(APIRoute):
    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Include exceptions resolved by FastAPI (auth and validation), even
        # when no endpoint body is reached. Snapshot visibility can change.
        async def private_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        await super().handle(scope, receive, private_response)

    def get_route_handler(self) -> Any:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            from fastapi.responses import JSONResponse

            try:
                return await original(request)
            except CommitError as exc:
                if request.method == "HEAD":
                    return Response(status_code=exc.status)
                return JSONResponse({"code": exc.status, "message": str(exc), "data": None}, status_code=exc.status)

        return handle


router = APIRouter(route_class=CommitRoute)
User = Annotated[Principal, Depends(async_current_user)]
DB = Annotated[AsyncSession, Depends(get_async_db)]


def service(db: DB, storage: Annotated[Any, Depends(get_storage)]) -> FileCommitService:
    return FileCommitService(db, storage)


Service = Annotated[FileCommitService, Depends(service)]


def success(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


async def create(request: Request, entity_id: str, body: CreateCommit, user: User, svc: Service) -> dict[str, Any]:
    return success(await svc.create(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id, body))


async def history(request: Request, entity_id: str, user: User, svc: Service, page: PageQuery = 1, page_size: PageSizeQuery = 30, desc: bool = True, slug: str | None = None) -> dict[str, Any]:
    if request.scope["route"].name.startswith("datasets:"):
        kb = await dataset(svc.db, entity_id, user.id)
        if kb is None:
            raise CommitError(404, "Dataset not found")
        query = select(CompilationVersion).where(CompilationVersion.kb_id == kb.id, CompilationVersion.tenant_id == kb.tenant_id)
        if slug:
            query = query.where(CompilationVersion.snapshot["slug"].astext == slug)
        total = await svc.db.scalar(select(func.count()).select_from(query.subquery()))
        if total or slug:
            query = query.order_by(CompilationVersion.create_time.desc() if desc else CompilationVersion.create_time.asc(), CompilationVersion.id).offset((page - 1) * page_size).limit(page_size)
            return success({"commits": [public_version(v) for v in await svc.db.scalars(query)], "page": page, "page_size": page_size, "total": total})
    folder = await svc.resolve(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id)
    return success(await svc.list_commits(folder, page, page_size, desc))


async def diff(request: Request, entity_id: str, user: User, svc: Service, from_id: str = Query(alias="from"), to_id: str = Query(alias="to")) -> dict[str, Any]:
    folder = await svc.resolve(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id)
    before, after = await svc.commit(folder, from_id), await svc.commit(folder, to_id)
    return success(diff_trees(before.tree_state, after.tree_state))


async def changes(request: Request, entity_id: str, user: User, svc: Service) -> dict[str, Any]:
    folder = await svc.resolve(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id)
    latest = await svc.latest(folder)
    state, _ = await svc.live(folder, await svc.rows(folder))
    return success([row for row in diff_trees(latest.tree_state if latest else {}, state) if row["file_id"] != folder.id])


async def detail(request: Request, entity_id: str, commit_id: str, user: User, svc: Service) -> dict[str, Any]:
    if request.scope["route"].name.startswith("datasets:"):
        kb = await dataset(svc.db, entity_id, user.id)
        if kb is None:
            raise CommitError(404, "Dataset not found")
        version = await svc.db.scalar(select(CompilationVersion).where(CompilationVersion.id == commit_id, CompilationVersion.kb_id == kb.id, CompilationVersion.tenant_id == kb.tenant_id))
        if version:
            return success(public_version(version, detail=True))
    folder = await svc.resolve(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id)
    commit = await svc.commit(folder, commit_id)
    return success({**public_commit(commit), "files": await svc.items(commit)})


async def files(request: Request, entity_id: str, commit_id: str, user: User, svc: Service) -> dict[str, Any]:
    folder = await svc.resolve(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id)
    return success(await svc.items(await svc.commit(folder, commit_id)))


async def tree(request: Request, entity_id: str, commit_id: str, user: User, svc: Service) -> dict[str, Any]:
    folder = await svc.resolve(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id)
    commit = await svc.commit(folder, commit_id)
    return success(build_tree(commit.tree_state, folder.id))


async def content(request: Request, entity_id: str, commit_id: str, file_id: str, user: User, svc: Service) -> dict[str, Any]:
    folder = await svc.resolve(request.scope["route"].name.split(":")[0], entity_id, user.tenant_id, user.id)
    data = await svc.content(await svc.commit(folder, commit_id), file_id)
    return success({"content": data.decode("utf-8", errors="replace")})


@router.get("/workspace-files/{file_id}/versions")
async def versions(file_id: str, user: User, svc: Service) -> dict[str, Any]:
    return success(await svc.versions(user.tenant_id, user.id, file_id))


# Static /diff must precede /{commit_id}. No skill or memory resolver exists.
for scope in ("workspaces", "datasets"):
    for suffix, method, endpoint in (
        ("/commits", "POST", create),
        ("/commits", "GET", history),
        ("/commits/diff", "GET", diff),
        ("/changes", "GET", changes),
        ("/commits/{commit_id}", "GET", detail),
        ("/commits/{commit_id}/files", "GET", files),
        ("/commits/{commit_id}/tree", "GET", tree),
        ("/commits/{commit_id}/files/{file_id}/content", "GET", content),
    ):
        router.add_api_route(
            f"/{scope}/{{entity_id}}{suffix}", endpoint, methods=[method], dependencies=[Depends(parse_pagination)] if endpoint is history else [], name=f"{scope}:{endpoint.__name__}"
        )
