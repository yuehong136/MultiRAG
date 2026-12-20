"""One authenticated command and a private, cursor-paginated gallery for Web chat and Studio."""

from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps.services.artwork_http import ArtworkRoute
from api.db.db_models import get_async_db
from api.db.services.image_generation_service import Gallery, run_reserved
from api.db.services.image_request import GenerationRequest, ImageGenerationError, ImageId
from api.db.services.image_usage_service import ImageUsageDenied, image_batch_usage, prefetch_image_prices
from api.identity.principal import AuthenticationSource, Principal
from api.utils.api_utils import async_current_user

router = APIRouter(prefix="/image-generations", route_class=ArtworkRoute)


async def _gallery(response: Response, user: Principal = Depends(async_current_user)) -> Gallery:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION:
        raise HTTPException(status_code=403, detail="interactive_login_required")
    response.headers["Cache-Control"] = "private, no-store"
    return Gallery(user.tenant_id, user.platform_user_id)


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


@router.post("", status_code=202, summary="提交一次生成或编辑图片的请求")
async def create_generation(
    body: GenerationRequest,
    background: BackgroundTasks,
    gallery: Gallery = Depends(_gallery),
    db: AsyncSession = Depends(get_async_db),
) -> dict[str, Any]:
    try:
        batch, created = await gallery.reserve(db, body)
    except ImageGenerationError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None
    if created:
        background.add_task(run_reserved, batch.id)
    return _ok(await gallery.detail(db, batch))


@router.get("", summary="列出当前用户的生图历史")
async def list_generations(
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: ImageId | None = None,
    gallery: Gallery = Depends(_gallery),
    db: AsyncSession = Depends(get_async_db),
) -> dict[str, Any]:
    try:
        history = await gallery.history(db, limit, cursor)
        if any(item["provider"] == "VolcEngine" for item in history["items"]):
            prefetch_image_prices()
        return _ok(history)
    except ImageGenerationError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None


@router.get("/{batch_id}", summary="查看生图任务和结果")
async def get_generation(batch_id: ImageId, gallery: Gallery = Depends(_gallery), db: AsyncSession = Depends(get_async_db)) -> dict[str, Any]:
    try:
        return _ok(await gallery.detail(db, await gallery.get(db, batch_id)))
    except ImageGenerationError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None


@router.get("/{batch_id}/usage", summary="查询本次生图已记录的个人用量")
async def get_generation_usage(batch_id: ImageId, gallery: Gallery = Depends(_gallery), db: AsyncSession = Depends(get_async_db)) -> dict[str, Any]:
    try:
        batch = await gallery.get(db, batch_id)
        return _ok(await image_batch_usage(db, batch))
    except ImageGenerationError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None
    except ImageUsageDenied:
        raise HTTPException(status_code=403, detail="image_usage_denied") from None


@router.post("/{batch_id}/save", summary="将对话中的生成结果独立保存在图库")
async def save_generation(batch_id: ImageId, gallery: Gallery = Depends(_gallery), db: AsyncSession = Depends(get_async_db)) -> dict[str, Any]:
    try:
        return _ok(await gallery.detail(db, await gallery.save(db, batch_id)))
    except ImageGenerationError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None


@router.delete("/{batch_id}", summary="删除生图历史并清理没有其他引用的文件")
async def remove_generation(batch_id: ImageId, gallery: Gallery = Depends(_gallery), db: AsyncSession = Depends(get_async_db)) -> dict[str, Any]:
    try:
        await gallery.remove(db, batch_id)
    except ImageGenerationError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.code) from None
    return _ok(True)
