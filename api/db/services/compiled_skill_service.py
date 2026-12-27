"""Remove compiled pages without changing source documents or installed skills."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationRow as Row
from api.db.db_models import Knowledgebase, Task
from api.db.services.file_commit_service import CommitError
from common.misc_utils import thread_pool_exec
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]
_RETIRED = "skill_retired"


def _prune(tree: list[Data], target: str) -> tuple[list[Data], set[str], str | None]:
    """Use the tree, never a path prefix, to identify a branch."""
    parent: str | None = None
    seen: set[str] = set()
    removed: set[str] = set()

    def visit(nodes: list[Data], ancestor: str | None, deleting: bool) -> list[Data]:
        nonlocal parent
        keep = []
        for node in nodes:
            key = node["skill_kwd"]
            if not isinstance(key, str) or not key or key in seen:
                raise CommitError(409, "Inconsistent compiled skill tree")
            seen.add(key)
            if key == target:
                parent = ancestor
            remove = deleting or key == target
            children = visit(node.get("children_kwd") or [], key, remove)
            if remove:
                removed.add(key)
            else:
                keep.append({**node, "children_kwd": children})
        return keep

    retained = visit(tree, None, False)
    return retained, removed, parent


def _unlink(page: Data, key: str) -> Data:
    """Keep the authored overview, removing only the generated directory entry."""
    children = [item for item in page["children_kwd"] if item != key]
    text = page["md_with_weight"]
    before, header, listing = text.rpartition("\n### Sub-groups (directories)\n")
    if header:
        listing = "".join(line for line in listing.splitlines(keepends=True) if not line.startswith(f"- **{key}/** ("))
        text = before + header + listing if children else before.removesuffix("\n## Contents\n")
    return {**page, "children_kwd": children, "md_with_weight": text}


async def _changes(db: AsyncSession, kb: Knowledgebase, index: CompilationIndex, target: str | None) -> tuple[list[Row], list[Data], bool]:
    query = select(Row).where(Row.tenant_id == kb.tenant_id, Row.kb_id == kb.id, Row.domain == "skill", Row.kind.in_(["skill", "skill_all"]))
    if target is None:
        return list(await db.scalars(query)), [], True

    root = (await db.scalars(query.where(Row.kind == "skill_all"))).one_or_none()
    if not root:
        return [], [], False
    directory = (await thread_pool_exec(index.read, [root.payload]))[0]
    tree = json.loads(directory["skill_with_weight"])
    retained, removed, parent = _prune(tree if isinstance(tree, list) else [tree], target)
    if not removed:
        return [], [], False
    if not retained:
        return list(await db.scalars(query)), [], True

    pages = query.where(Row.kind == "skill", Row.payload["skill_kwd"].astext.in_(removed))
    affected = [root, *await db.scalars(pages)]
    replacements = [{**directory, "skill_with_weight": json.dumps(retained, ensure_ascii=False)}]
    if parent:
        row = (await db.scalars(query.where(Row.kind == "skill", Row.payload["skill_kwd"].astext == parent))).one_or_none()
        if not row:
            raise CommitError(409, "Compiled parent page not found")
        affected.append(row)
        replacements.append(_unlink((await thread_pool_exec(index.read, [row.payload]))[0], target))
    return affected, replacements, False


async def _drain(db: AsyncSession, index: CompilationIndex) -> set[str]:
    """Retain a retryable SQL cleanup receipt until physical deletion is verified."""
    stmt = delete(Row).where(Row.tenant_id == index.tenant_id, Row.kb_id == index.kb_id, Row.domain == _RETIRED).returning(Row.id, Row.payload)
    pending: dict[str, Data] = dict((await db.execute(stmt)).tuples().all())
    if pending:
        await thread_pool_exec(index.remove_verified, list(pending.values()))
    return set(pending)


async def _stage(index: CompilationIndex, replacements: list[Data]) -> list[Data]:
    if not replacements:
        return []
    # A cancelled request cannot stop an in-flight synchronous Milvus insert.
    writing = asyncio.create_task(thread_pool_exec(index.write, replacements))
    try:
        return await asyncio.shield(writing)
    except asyncio.CancelledError:
        await thread_pool_exec(index.remove_verified, await writing)
        raise


async def _delete(db: AsyncSession, kb: Knowledgebase, target: str | None) -> int:
    # The caller acquired the dataset's write lock, shared with task admission
    # and publication. Reading the task under that lock serializes new builds.
    tenant, dataset = kb.tenant_id, kb.id
    index = CompilationIndex(tenant, dataset, kb.name)
    operation = "skill:" + hashlib.sha256(json.dumps(target).encode()).hexdigest()
    if operation in await _drain(db, index):
        # A retry after a committed delete must not remove a newly compiled
        # node which now reuses the same logical name.
        await db.commit()
        return 0
    if kb.skill_task_id and await db.scalar(select(Task.id).where(Task.id == kb.skill_task_id, Task.progress >= 0, Task.progress < 1)):
        raise CommitError(409, "Skill compilation in progress")

    affected, replacements, clear = await _changes(db, kb, index, target)
    old_parts = [part for row in affected for part in row.payload.get("parts", [])]
    staged = await _stage(index, replacements)
    try:
        revised = {item["id"]: item for item in staged}
        deleted = 0
        for row in affected:
            if row.id in revised:
                update = revised[row.id]
                # A partial edit does not change which documents contributed.
                for field in ("input_document_ids", "method_generation"):
                    if field in row.payload:
                        update[field] = row.payload[field]
                row.payload = update
            else:
                await db.delete(row)
                deleted += 1
        if clear:
            kb.skill_task_id = None
            kb.skill_task_finish_at = None
        if old_parts:
            db.add(Row(tenant_id=tenant, kb_id=dataset, id=operation, domain=_RETIRED, kind=_RETIRED, doc_id=dataset, payload={"parts": old_parts}))
        await db.commit()
    except BaseException:
        await db.rollback()
        if staged:
            # A connection loss may be reported after COMMIT reached the DB.
            live = select(Row.payload).where(Row.tenant_id == tenant, Row.kb_id == dataset, Row.domain == "skill", Row.id.in_([r["id"] for r in staged]))
            published: list[Data] = list(await db.scalars(live))
            await thread_pool_exec(index.remove_verified, [row for row in staged if row not in published])
        raise

    if old_parts:
        await _drain(db, index)
        await db.commit()
    return deleted


async def delete_skills(db: AsyncSession, kb: Knowledgebase, target: str | None) -> int:
    try:
        return await _delete(db, kb, target)
    except CommitError:
        raise
    except Exception as error:
        await db.rollback()
        logging.exception("Compiled skill deletion failed")
        raise CommitError(503, "Skill deletion could not be confirmed. Please retry.") from error
