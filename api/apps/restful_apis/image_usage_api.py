"""Authenticated reporting on platform image generation, independent of gateway enablement."""

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.services import image_usage_service
from api.identity.principal import AuthenticationSource, Principal
from api.utils.api_utils import async_current_user

router = APIRouter()


@router.get("/image-usage", summary="按模型、来源和 Agent 汇总平台生图用量")
async def image_usage(
    days: int = 7,
    scope: Literal["mine", "tenant"] = "mine",
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> dict[str, Any]:
    if user.authentication.source is AuthenticationSource.SDK_API_TOKEN:
        raise HTTPException(status_code=403, detail="Image usage requires an interactive login")
    if days not in (1, 7, 30):
        raise HTTPException(status_code=422, detail="days must be one of 1, 7 or 30")
    try:
        summary = await image_usage_service.image_usage_summary(db, tenant_id=user.tenant_id, actor_id=user.platform_user_id, days=days, scope=scope, now=datetime.now(UTC))
    except image_usage_service.ImageUsageDenied:
        raise HTTPException(status_code=403, detail="Not authorized for this usage scope") from None
    return {"code": 0, "message": "success", "data": summary}
