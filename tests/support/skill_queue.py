"""Isolation of the durable skill queue, and an index that must stay untouched."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db.db_models import SkillOperation


@pytest.fixture(autouse=True)
async def isolate_worker_queue(bootstrapped_async_engine: Any) -> AsyncIterator[None]:
    """Discard this test's durable jobs only after assertions, within scratch PG.

    Several fault tests intentionally leave pending jobs. A later worker must not
    claim them using a different test's object-store fake.
    """
    sessions = async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False)
    async with sessions() as db:
        previous = list(await db.scalars(sa.select(SkillOperation.id)))
    yield
    async with sessions() as db:
        await db.execute(sa.delete(SkillOperation).where(SkillOperation.id.not_in(previous)))
        await db.commit()


class NoModels:
    async def delete(self, name: str, version_ids: list[str] | None = None) -> None:
        raise AssertionError("Unindexed assets must not invent an index")
