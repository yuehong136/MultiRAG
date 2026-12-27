"""Replace selected published outputs under the dataset lock and retire immutable parts."""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationRow as Row
from common.misc_utils import thread_pool_exec
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]


async def drain_retired(db: AsyncSession, index: CompilationIndex, retired: str) -> set[str]:
    """Retain a retryable SQL cleanup receipt until physical deletion is verified."""
    stmt = delete(Row).where(Row.tenant_id == index.tenant_id, Row.kb_id == index.kb_id, Row.domain == retired).returning(Row.id, Row.payload)
    pending: dict[str, Data] = dict((await db.execute(stmt)).tuples().all())
    if pending:
        await thread_pool_exec(index.remove_verified, list(pending.values()))
    return set(pending)


async def stage_index(index: CompilationIndex, replacements: list[Data]) -> list[Data]:
    if not replacements:
        return []
    # A cancelled request cannot stop an in-flight synchronous Milvus insert.
    writing = asyncio.create_task(thread_pool_exec(index.write, replacements))
    try:
        return await asyncio.shield(writing)
    except asyncio.CancelledError:
        await thread_pool_exec(index.remove_verified, await writing)
        raise


async def replace_outputs(
    db: AsyncSession, index: CompilationIndex, affected: list[Row], replacements: list[Data], *, domain: str, retired: str, operation: str, preserve: tuple[str, ...] = ()
) -> int:
    """Publish replacements atomically, compensating only writes which did not commit."""
    tenant, dataset = index.tenant_id, index.kb_id
    old_parts = [part for row in affected for part in row.payload.get("parts", [])]
    staged = await stage_index(index, replacements)
    try:
        revised = {item["id"]: item for item in staged}
        deleted = 0
        for row in affected:
            if row.id in revised:
                update = revised[row.id]
                for field in preserve:
                    if field in row.payload:
                        update[field] = row.payload[field]
                row.payload = update
            else:
                await db.delete(row)
                deleted += 1
        if old_parts:
            db.add(Row(tenant_id=tenant, kb_id=dataset, id=operation, domain=retired, kind=retired, doc_id=dataset, payload={"parts": old_parts}))
        await db.commit()
    except BaseException:
        await db.rollback()
        if staged:
            # A connection loss may be reported after COMMIT reached the DB.
            live = select(Row.payload).where(Row.tenant_id == tenant, Row.kb_id == dataset, Row.domain == domain, Row.id.in_([r["id"] for r in staged]))
            published: list[Data] = list(await db.scalars(live))
            await thread_pool_exec(index.remove_verified, [row for row in staged if row not in published])
        raise

    if old_parts:
        await drain_retired(db, index, retired)
        await db.commit()
    return deleted
