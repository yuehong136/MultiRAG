from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import get_async_db
from api.db.services.stats_service import StatsService
from api.utils.api_utils import Principal, async_current_user, get_data_error_result, get_json_result, server_error_response
from common.constants import RetCode

router = APIRouter()


def _stats_date(value: str, *, end: bool = False) -> datetime:
    if len(value) == 10:
        return datetime.strptime(value, "%Y-%m-%d") + timedelta(days=int(end))
    if len(value) == 19 and value[10] == " ":
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or value[10:11] != "T":
        raise ValueError("Expected an RFC 3339 timestamp")
    return parsed.astimezone(UTC).replace(tzinfo=None)


@router.get("/system/stats", summary="获取API使用统计", response_description="成功获取API使用统计")
async def stats(
    request: Request,
    from_date: str | None = None,
    to_date: str | None = None,
    canvas_id: str | None = None,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    for key in ("from_date", "to_date", "canvas_id"):
        values = request.query_params.getlist(key)
        if len(values) > 1 or (values and not values[0].strip()):
            return get_data_error_result(retcode=RetCode.ARGUMENT_ERROR, retmsg="Invalid stats query.")
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        start = _stats_date(from_date) if from_date else (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = _stats_date(to_date, end=True) if to_date else now
    except (ValueError, OverflowError):
        return get_data_error_result(retcode=RetCode.ARGUMENT_ERROR, retmsg="Invalid stats date.")
    if start >= end:
        return get_data_error_result(retcode=RetCode.ARGUMENT_ERROR, retmsg="Invalid date range.")
    try:
        return get_json_result(data=await StatsService.get_stats(db, user.id, start, end, canvas_id))
    except (PermissionError, LookupError):
        if canvas_id is None:
            return get_data_error_result(retmsg="Tenant not found!")
        return get_data_error_result(retcode=RetCode.AUTHENTICATION_ERROR, retmsg="No authorization.")
    except Exception as exc:
        return server_error_response(exc)
