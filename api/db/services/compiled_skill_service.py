"""Remove compiled pages without changing source documents or installed skills."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationRow as Row
from api.db.db_models import Knowledgebase, Task
from api.db.services.compiled_output_service import drain_retired, replace_outputs
from api.db.services.file_commit_service import CommitError
from common.misc_utils import thread_pool_exec
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]
_RETIRED = "skill_retired"


def skill_directory(row: Data) -> tuple[list[Data], dict[str, Data], dict[str, str]]:
    # The published tree, not slash placement in a title, defines ancestry.
    nodes: dict[str, Data] = {}
    parents: dict[str, str] = {}

    def visit(records: list[Data], parent: str | None) -> list[Data]:
        items = []
        for item in records:
            key = item["skill_kwd"]
            if not key or key in nodes:
                raise CommitError(503, "Invalid compiled skill directory")
            if parent:
                parents[key] = parent
            summary: Data = {"kwd": key, "title": key, "page_type": "skill", "inlinks": int(parent is not None)}
            nodes[key] = summary
            children = visit(item.get("children_kwd", []), key)
            summary.update(children=children, outlinks=len(children))
            items.append(summary)
        return items

    tree = visit(json.loads(row["skill_with_weight"]), None)
    return tree, nodes, parents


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


async def _delete(db: AsyncSession, kb: Knowledgebase, target: str | None) -> int:
    # The caller acquired the dataset's write lock, shared with task admission
    # and publication. Reading the task under that lock serializes new builds.
    tenant, dataset = kb.tenant_id, kb.id
    index = CompilationIndex(tenant, dataset, kb.name)
    operation = "skill:" + hashlib.sha256(json.dumps(target).encode()).hexdigest()
    if operation in await drain_retired(db, index, _RETIRED):
        # A retry after a committed delete must not remove a newly compiled
        # node which now reuses the same logical name.
        await db.commit()
        return 0
    if kb.skill_task_id and await db.scalar(select(Task.id).where(Task.id == kb.skill_task_id, Task.progress >= 0, Task.progress < 1)):
        raise CommitError(409, "Skill compilation in progress")

    affected, replacements, clear = await _changes(db, kb, index, target)
    if clear:
        kb.skill_task_id = None
        kb.skill_task_finish_at = None
    return await replace_outputs(db, index, affected, replacements, domain="skill", retired=_RETIRED, operation=operation, preserve=("input_document_ids", "method_generation"))


async def delete_skills(db: AsyncSession, kb: Knowledgebase, target: str | None) -> int:
    try:
        return await _delete(db, kb, target)
    except CommitError:
        raise
    except Exception as error:
        await db.rollback()
        logging.exception("Compiled skill deletion failed")
        raise CommitError(503, "Skill deletion could not be confirmed. Please retry.") from error
