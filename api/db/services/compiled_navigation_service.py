"""Versioned edits to published navigation, independent of source documents and Wiki pages."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections import defaultdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationRow as Row
from api.db.db_models import Document, Knowledgebase, Task
from api.db.services.compiled_output_service import drain_retired, replace_outputs
from api.db.services.file_commit_service import CommitError
from common.misc_utils import thread_pool_exec
from core.advanced_rag.knowlege_compile._common import tokenize_for_search
from core.advanced_rag.knowlege_compile.dataset_nav import normalize_navigation_row
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]
_RETIRED = "nav_retired"


async def navigation_rows(db: AsyncSession, kb: Knowledgebase) -> list[Row]:
    query = select(Row).where(Row.tenant_id == kb.tenant_id, Row.kb_id == kb.id, Row.domain == "structure", Row.kind == "dataset_nav")
    return list(await db.scalars(query.order_by(Row.doc_id, Row.payload["template_order"].as_integer(), Row.id).execution_options(populate_existing=True)))


def revision_of(manifests: list[Data]) -> str:
    """Part keys change even when a new publication reuses stable logical node ids."""
    encoded = json.dumps({item["id"]: item for item in manifests}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def navigation_item(row: Data) -> Data:
    try:
        return normalize_navigation_row(row)
    except ValueError as error:
        raise CommitError(409, "Inconsistent navigation tree") from error


def _members(row: Data) -> list[str]:
    return row["doc_ids_kwd"] if row.get("type_kwd") == "nav_cluster" else [row["doc_id"]]


def _rebuild(cluster: Data, children: list[Data]) -> Data:
    """Derive the summary and centroid from survivors, never the previous ancestor."""
    descriptions = []
    for child in children:
        if "content_with_weight" in child:
            descriptions.append(json.loads(child["content_with_weight"])["description"])
        else:
            descriptions.append(child["md_with_weight"])
    summary = "\n".join(descriptions)
    members = [doc for child in children for doc in _members(child)]
    tokens, fine = tokenize_for_search(summary)
    updated = {k: value for k, value in cluster.items() if not re.fullmatch(r"q_\d+_vec", k)}
    updated.update(
        doc_ids_kwd=members, doc_count_int=len(members), content_with_weight=json.dumps({"type": "nav_cluster", "description": summary}, ensure_ascii=False), content_ltks=tokens, content_sm_ltks=fine
    )
    if "md_with_weight" in updated:
        updated["md_with_weight"] = summary
    # A legacy tree without a common vector space stays text-searchable.
    for field in children[0]:
        if re.fullmatch(r"q_\d+_vec", field) and all(field in child for child in children):
            vectors = [child[field] for child in children]
            total = [math.fsum(column) for column in zip(*vectors, strict=True)]
            norm = math.hypot(*total)
            updated[field] = [v / norm for v in total] if norm else vectors[0]
    return updated


def _prune(rows: list[Data], target: str) -> tuple[set[str], list[Data]]:
    """Follow direct parent links. A detached sibling can be a new root after a source reset."""
    rows = [navigation_item(row) for row in rows]
    by_id = {r["id"]: r for r in rows}
    if target not in by_id:
        raise CommitError(404, "Navigation node not found")
    names: dict[str, str] = {}
    children: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        if row.get("type_kwd") == "nav_cluster":
            name = row["name"]
            if not name or name == "root" or name in names:
                raise CommitError(409, "Inconsistent navigation tree")
            names[name] = row["id"]
        children[row.get("parent_kwd", "root")].append(row["id"])

    affected: set[str] = set()
    removed_docs: set[str] = set()
    pending = [target]
    while pending:
        current = pending.pop()
        if current in affected:
            raise CommitError(409, "Inconsistent navigation tree")
        affected.add(current)
        row = by_id[current]
        if row.get("type_kwd") == "nav_cluster":
            pending.extend(children[row["name"]])
        else:
            removed_docs.add(row["doc_id"])
    if set(_members(by_id[target])) != removed_docs:
        raise CommitError(409, "Inconsistent navigation membership")

    updated: dict[str, Data] = {}
    parent = by_id[target].get("parent_kwd", "root")
    while parent in names:
        key = names[parent]
        if key in affected:
            raise CommitError(409, "Inconsistent navigation tree")
        affected.add(key)
        cluster = by_id[key]
        survivors = [by_id[item] for item in children[parent] if item not in affected or item in updated]
        expected = set(_members(cluster)) - removed_docs
        if expected != {doc for child in survivors for doc in _members(child)}:
            raise CommitError(409, "Inconsistent navigation membership")
        if survivors:
            updated[key] = by_id[key] = _rebuild(cluster, survivors)
        parent = cluster.get("parent_kwd", "root")

    if any(removed_docs.intersection(_members(row)) for row in rows if row["id"] not in affected):
        raise CommitError(409, "Inconsistent navigation membership")
    return affected, list(updated.values())


async def _delete(db: AsyncSession, kb: Knowledgebase, target: str | None, revision: str) -> int:
    index = CompilationIndex(kb.tenant_id, kb.id, kb.name)
    operation = "nav:" + hashlib.sha256(json.dumps([revision, target]).encode()).hexdigest()
    if operation in await drain_retired(db, index, _RETIRED):
        await db.commit()
        return 0

    # The route holds the same dataset lock as publication. Do not take
    # document locks in the reverse order while checking in-flight parses.
    active = select(Task.id).join(Document, Task.doc_id == Document.id).where(Document.kb_id == kb.id, Document.status == "1", Task.progress >= 0, Task.progress < 1)
    if await db.scalar(active.limit(1)):
        raise CommitError(409, "Document compilation in progress")
    rows = await navigation_rows(db, kb)
    manifests = [row.payload for row in rows]
    if revision_of(manifests) != revision:
        raise CommitError(409, "Navigation changed. Refresh and confirm again.")
    replacements: list[Data] = []
    if target is not None:
        contents = await thread_pool_exec(index.read, manifests)
        affected, replacements = await thread_pool_exec(_prune, contents, target)
        rows = [row for row in rows if row.id in affected]
    return await replace_outputs(db, index, rows, replacements, domain="structure", retired=_RETIRED, operation=operation)


async def delete_navigation(db: AsyncSession, kb: Knowledgebase, target: str | None, revision: str) -> int:
    try:
        return await _delete(db, kb, target, revision)
    except CommitError:
        raise
    except Exception as error:
        await db.rollback()
        logging.exception("Navigation removal failed")
        raise CommitError(503, "Navigation removal could not be confirmed. Please retry.") from error
