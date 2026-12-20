"""Interactive video generation with private history and authenticated Range downloads."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.services.platform_videos import first_frame, platform_jobs, platform_target
from api.identity.principal import AuthenticationSource, Principal
from api.media.video_jobs import VideoJobs, VideoOwner, video_content, video_view
from api.utils.api_utils import async_current_user
from common.video_protocol import VideoSize, VideoSpec, default_video_size

router = APIRouter(prefix="/videos")
Identifier = Annotated[str, Field(pattern="^[a-f0-9]{32}$")]


class VideoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    request_id: str = Field(pattern="^[a-zA-Z0-9_-]{8,96}$")
    model_id: Identifier
    prompt: str = Field(min_length=1, max_length=2000)
    seconds: Literal[5, 10] = 5
    size: VideoSize = "1280x720"
    frame_id: Identifier | None = None


async def _owner(response: Response, user: Principal = Depends(async_current_user), db: AsyncSession = Depends(get_async_db)) -> VideoOwner:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION:
        raise HTTPException(status_code=403, detail="interactive_login_required")
    response.headers["Cache-Control"] = "private, no-store"
    await db.commit()
    return VideoOwner("platform", user.tenant_id, user.platform_user_id)


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "success", "data": data}


@router.post("", status_code=202, summary="创建短视频任务")
async def create_video(body: VideoRequest, owner: VideoOwner = Depends(_owner), db: AsyncSession = Depends(get_async_db), jobs: VideoJobs = Depends(platform_jobs)) -> dict[str, Any]:
    target = await platform_target(db, owner.tenant_id, body.model_id)
    await db.commit()
    frame = await first_frame(owner.owner_id, body.frame_id)
    size = body.size if "size" in body.model_fields_set else default_video_size(target)
    spec = VideoSpec(body.prompt.strip(), body.seconds, size, frame)
    job = await jobs.submit(owner, body.request_id, body.model_id, target.model, target, spec, frame_id=body.frame_id)
    return _ok(video_view(job))


@router.get("", summary="当前用户的视频任务")
async def list_videos(
    owner: VideoOwner = Depends(_owner), jobs: VideoJobs = Depends(platform_jobs), limit: Annotated[int, Query(ge=1, le=50)] = 20, cursor: Identifier | None = None
) -> dict[str, Any]:
    page = await jobs.history(owner, limit + 1, cursor)
    return _ok({"items": [video_view(job) for job in page[:limit]], "next_cursor": page[limit - 1].id if len(page) > limit else None})


@router.get("/{video_id}", summary="查询短视频任务")
async def get_video(video_id: Identifier, owner: VideoOwner = Depends(_owner), jobs: VideoJobs = Depends(platform_jobs)) -> dict[str, Any]:
    job = await jobs.read(owner, video_id)
    return _ok(video_view(job))


@router.post("/{video_id}/cancel", summary="尝试取消上游视频任务")
async def cancel_video(video_id: Identifier, owner: VideoOwner = Depends(_owner), jobs: VideoJobs = Depends(platform_jobs)) -> dict[str, Any]:
    return _ok(video_view(await jobs.cancel(owner, video_id)))


@router.delete("/{video_id}", summary="移除本人的视频记录及文件")
async def delete_video(video_id: Identifier, owner: VideoOwner = Depends(_owner), jobs: VideoJobs = Depends(platform_jobs)) -> dict[str, Any]:
    await jobs.remove(owner, video_id)
    return _ok(True)


@router.head("/{video_id}/content", include_in_schema=False)
@router.get("/{video_id}/content", summary="按字节范围读取视频")
async def content(video_id: Identifier, request: Request, owner: VideoOwner = Depends(_owner), jobs: VideoJobs = Depends(platform_jobs), download: bool = False) -> Response:
    video = video_content(await jobs.read(owner, video_id))
    return video.response(request.headers.get("range"), head=request.method == "HEAD", download=download)
