"""Daily API session counters, scoped to the authenticated tenant or one agent."""

from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import UserTenantRole
from api.db.db_models import API4Conversation, Dialog, UserTenant
from api.db.services.canvas_service import require_agent_access
from common.constants import StatusEnum

Stats = dict[str, list[tuple[str, int | float]]]


class StatsService:
    @staticmethod
    async def get_stats(db: AsyncSession, user_id: str, start: datetime, end: datetime, canvas_id: str | None) -> Stats:
        """Aggregate UTC timestamps in [start, end), never mixing chats and agents."""
        row = API4Conversation
        day = func.date(row.create_date).label("day")
        query = select(
            day,
            func.count(row.id).label("pv"),
            func.count(func.distinct(row.user_id)).label("uv"),
            func.sum(row.tokens).label("tokens"),
            func.sum(row.duration).label("duration"),
            func.avg(row.round).label("round"),
            func.sum(row.thumb_up).label("thumb_up"),
        ).where(row.create_date >= start, row.create_date < end)

        if canvas_id is not None:
            await require_agent_access(db, canvas_id, user_id)
            query = query.where(row.dialog_id == canvas_id, row.source == "agent")
        else:
            owned = select(UserTenant.tenant_id).where(
                UserTenant.user_id == user_id,
                UserTenant.tenant_id == user_id,
                UserTenant.status == StatusEnum.VALID.value,
                UserTenant.role == UserTenantRole.OWNER,
            )
            if await db.scalar(owned) is None:
                raise LookupError("Tenant not found!")
            # The iframe writer and older imports use all four spellings.
            query = query.join(Dialog, Dialog.id == row.dialog_id).where(Dialog.tenant_id == user_id, or_(row.source.is_(None), row.source.in_(("", "none", "dialog"))))

        result: Stats = {"pv": [], "uv": [], "speed": [], "tokens": [], "round": [], "thumb_up": []}
        for record in (await db.execute(query.group_by(day).order_by(day))).mappings():
            date = str(record["day"])
            tokens, duration = float(record["tokens"]), float(record["duration"])
            result["pv"].append((date, record["pv"]))
            result["uv"].append((date, record["uv"]))
            result["speed"].append((date, tokens / duration if duration > 0 else 0.0))
            result["tokens"].append((date, tokens / 1000.0))
            result["round"].append((date, float(record["round"])))
            result["thumb_up"].append((date, record["thumb_up"]))
        return result
