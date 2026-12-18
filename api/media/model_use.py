"""Job reservation and model deletion share a row lock, never provider credentials."""

from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageBatch, TenantModel

ACTIVE_IMAGE_STATES = ("queued", "running")
# Past this window a crashed dispatch has an unknown outcome and is never replayed.
IMAGE_WINDOW = timedelta(minutes=30)


def active_image_batch(now: datetime) -> ColumnElement[bool]:
    return ImageBatch.state.in_(ACTIVE_IMAGE_STATES) & (ImageBatch.created_at >= now - IMAGE_WINDOW)


async def hold_registration(db: AsyncSession, model_id: str) -> bool:
    """Pin only the ID until the new job commits. Configuration still comes from the caller's catalog."""
    query = select(TenantModel.id).where(TenantModel.id == model_id).with_for_update(read=True, key_share=True)
    return (await db.scalar(query)) is not None
