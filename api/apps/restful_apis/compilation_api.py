"""Dataset-scoped compiled views. No output row can mutate a native source chunk."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from api.apps.restful_apis.file_commit_api import CommitRoute, success
from api.db.db_models import CompilationRow as Row
from api.db.db_models import Document, Knowledgebase, Task, get_async_db
from api.db.services import structure_graph_service as graphs_service
from api.db.services import wiki_sources
from api.db.services.compilation_service import can_write_dataset, dataset, document_mark, page_payload, page_version
from api.db.services.compilation_template_group_service import saved_template_names
from api.db.services.compiled_navigation_service import delete_navigation, navigation_chapter_matches, navigation_item, navigation_rows, revision_of
from api.db.services.compiled_skill_service import delete_skills, skill_directory
from api.db.services.dataset_structure_service import structure_documents, structure_kind, visible_graph_sources
from api.db.services.file_commit_service import CommitError
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID
from api.utils.api_utils import async_current_tenant_id
from api.utils.pagination_utils import PageQuery, PageSizeQuery, parse_pagination
from common import settings
from common.constants import TaskStatus
from common.misc_utils import thread_pool_exec
from core.advanced_rag.knowlege_compile.structure import is_page_index, order_page_index
from core.advanced_rag.knowlege_compile.wiki import WIKI_PAGE_COMPILE_KWD
from core.utils.compilation_index import CompilationIndex

router = APIRouter(prefix="/datasets/{dataset_id}", route_class=CommitRoute)
DB = Annotated[AsyncSession, Depends(get_async_db)]
User = Annotated[str, Depends(async_current_tenant_id)]
Data = dict[str, Any]


async def _dataset(dataset_id: str, user: User, db: DB, *, write: bool = False) -> Knowledgebase:
    kb = await dataset(db, dataset_id, user, write=write)
    if kb is None:
        raise CommitError(404, "Dataset not found")
    return kb


async def read(dataset_id: str, user: User, db: DB) -> Knowledgebase:
    return await _dataset(dataset_id, user, db)


async def write(dataset_id: str, user: User, db: DB) -> Knowledgebase:
    return await _dataset(dataset_id, user, db, write=True)


Read = Annotated[Knowledgebase, Depends(read)]
Write = Annotated[Knowledgebase, Depends(write)]


def _index(kb: Knowledgebase) -> CompilationIndex:
    return CompilationIndex(kb.tenant_id, kb.id, kb.name)


async def _read(kb: Knowledgebase, manifests: list[Data]) -> list[Data]:
    return await thread_pool_exec(_index(kb).read, manifests)


def _scope(kb: Knowledgebase) -> tuple[Any, ...]:
    return Row.tenant_id == kb.tenant_id, Row.kb_id == kb.id


async def _navigation_snapshot(db: DB, kb: Knowledgebase, user: str) -> Data:
    manifests = [record.payload for record in await navigation_rows(db, kb)]
    try:
        contents = await _read(kb, manifests)
    except KeyError as error:
        if manifests != [record.payload for record in await navigation_rows(db, kb)]:
            raise CommitError(409, "Navigation changed. Please refresh.") from error
        raise CommitError(503, "Navigation data unavailable") from error
    names = dict((await db.execute(select(Document.id, Document.name).where(Document.kb_id == kb.id, Document.status == "1"))).tuples().all())
    clusters = []
    documents: dict[str, Data] = {}
    for value in contents:
        row = navigation_item(value)
        doc_id = row["doc_id"]
        item = {"id": row["id"], "parent_kwd": row.get("parent_kwd", "root")}
        if row.get("type_kwd") == "nav_cluster":
            members = row["doc_ids_kwd"]
            if members and set(members) <= names.keys():
                clusters.append({**item, "name": row["name"], "doc_ids_kwd": members, "md_with_weight": json.loads(row["content_with_weight"])["description"]})
        elif doc_id in names and doc_id not in documents:
            summary = json.loads(row["content_with_weight"])["description"] if row.get("type_kwd") == "nav_doc" else row["md_with_weight"].removeprefix(f"- **{doc_id}**: ")
            documents[doc_id] = {**item, "doc_id": doc_id, "name": names[doc_id], "md_with_weight": summary}
    parents = {c["name"] for c in clusters}
    for node in [*clusters, *documents.values()]:
        if node["parent_kwd"] not in parents:
            node["parent_kwd"] = "root"
    if not await dataset(db, kb.id, user) or manifests != [record.payload for record in await navigation_rows(db, kb)]:
        raise CommitError(409, "Navigation changed. Please refresh.")
    return {
        "revision": revision_of(manifests),
        "can_delete": await can_write_dataset(db, kb.id, user),
        "doc_count": len(documents),
        "doc_ids_kwd": list(documents),
        "clusters": clusters,
        "documents": list(documents.values()),
    }


def _navigation_items(snapshot: Data, parent: str | None, keywords: str, chapters: dict[str, list[str]] | None = None) -> Data:
    clusters, documents = snapshot["clusters"], snapshot["documents"]
    rows = [*clusters, *documents]
    term = keywords.strip().casefold()
    parents = {row["parent_kwd"] for row in rows}
    matching_clusters: set[str] = set()
    ancestors: set[str] = set()
    matches: dict[str, Data] = {}
    if term:
        links = {row["name"]: row["parent_kwd"] for row in clusters}
        for row in documents if parent is None else rows:
            if parent is not None and row["parent_kwd"] != parent:
                continue
            direct = any(term in row[field].casefold() for field in ("name", "md_with_weight"))
            titles = chapters.get(row["doc_id"], []) if chapters else []
            if not direct and not titles:
                continue
            if "doc_id" in row:
                hit: Data = {"matched": True, "match_kind": "doc"}
                if titles:
                    hit.update(match_kind="both" if direct else "chapter", matched_chapters=titles)
                matches[row["id"]] = hit
            if parent is None:
                cursor = row["parent_kwd"]
                if cursor in links:
                    matching_clusters.add(cursor)
                while cursor in links and cursor not in ancestors:
                    ancestors.add(cursor)
                    cursor = links[cursor]
            elif "doc_id" not in row:
                ancestors.add(row["name"])
    items = []
    for row in rows:
        cluster = "doc_ids_kwd" in row
        if parent is not None and row["parent_kwd"] != parent:
            continue
        if parent is None and not term and row["parent_kwd"] != "root":
            continue
        if term and row["id"] not in matches and not (cluster and row["name"] in ancestors):
            continue
        item = {
            "id": row["id"],
            "name": row["name"],
            "parent_kwd": row["parent_kwd"],
            "description": row["md_with_weight"],
            "doc_count": len(row["doc_ids_kwd"]) if cluster else 1,
            "type": "cluster" if cluster else "doc",
            "has_children": cluster and row["name"] in parents,
        }
        if not cluster:
            item["doc_id"] = row["doc_id"]
            item.update(matches.get(row["id"], {}))
        items.append(item)
    # Search counts the distinct direct parents of matching leaves. An orphan
    # is still visible, even when it is the sole result and total is zero.
    total = len(items)
    if parent is None:
        total = len(matching_clusters) if term else sum(item["type"] == "cluster" for item in items)
    return {"total": total, "items": items, "revision": snapshot["revision"], "can_delete": snapshot["can_delete"], "doc_count": snapshot["doc_count"]}


@router.get("/navigation")
async def navigation(db: DB, kb: Read, user: User, response: Response, keywords: str = "") -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    snapshot = await _navigation_snapshot(db, kb, user)
    chapters = await navigation_chapter_matches(db, kb, user, set(snapshot["doc_ids_kwd"]), keywords, revision=snapshot["revision"]) if keywords.strip() else None
    return success(_navigation_items(snapshot, None, keywords, chapters))


@router.get("/navigation/{name:path}/children")
async def navigation_children(db: DB, kb: Read, user: User, response: Response, name: str, keywords: str = "") -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    snapshot = await _navigation_snapshot(db, kb, user)
    if name not in {row["name"] for row in snapshot["clusters"]}:
        raise CommitError(404, "Navigation cluster not found")
    return success(_navigation_items(snapshot, name, keywords))


Revision = Annotated[str, Query(pattern="^[0-9a-f]{64}$")]


@router.delete("/navigation")
async def clear_navigation(db: DB, kb: Write, revision: Revision) -> Data:
    return success({"deleted": await delete_navigation(db, kb, None, revision)})


@router.delete("/navigation/{node_id}")
async def remove_navigation_node(db: DB, kb: Write, node_id: str, revision: Revision) -> Data:
    return success({"deleted": await delete_navigation(db, kb, node_id, revision)})


def _probe(visible: bool) -> Response:
    return Response(status_code=200 if visible else 404, headers={"Cache-Control": "private, no-store"})


def _published_pages(kb: Knowledgebase) -> tuple[Any, ...]:
    """Apply source visibility before HEAD, counts, filters and offsets."""
    sources = Row.payload["source_doc_ids"]
    documents = select(func.coalesce(func.jsonb_agg(Document.id), func.jsonb_build_array())).where(Document.kb_id == kb.id, Document.status == "1").scalar_subquery()
    return (*_scope(kb), Row.domain == "wiki", Row.kind == WIKI_PAGE_COMPILE_KWD, or_(sources.is_(None), and_(func.jsonb_typeof(sources) == "array", sources.contained_by(documents.cast(JSONB)))))


@router.head("/artifacts")
async def has_artifact(db: DB, kb: Read) -> Response:
    published = await db.scalar(select(Row.id).where(*_published_pages(kb)).limit(1))
    return _probe(published is not None)


async def _skill_root(kb: Knowledgebase, db: DB) -> Data | None:
    return await db.scalar(select(Row.payload).where(*_scope(kb), Row.domain == "skill", Row.kind == "skill_all"))


async def _live_skills(kb: Knowledgebase, user: User, db: DB, root: Data) -> bool:
    """Protect the ordinary tree and markdown views after a source is retired."""
    if not await dataset(db, kb.id, user) or root != await _skill_root(kb, db):
        return False
    marks = root.get("method_generation", {}).get("documents", {})
    ids = set(root.get("input_document_ids", [])) | set(marks)
    if not ids:
        return True  # Legacy trees did not always include an input receipt.
    docs = await db.scalars(
        select(Document)
        .options(load_only(Document.id, Document.kb_id, Document.update_time, Document.content_hash, Document.auth, Document.run, Document.status))
        .where(Document.kb_id == kb.id, Document.id.in_(ids), Document.status == "1", Document.run == TaskStatus.DONE.value)
    )
    current = {d.id: document_mark(d) for d in docs}
    return current.keys() == ids and (not marks or marks == current)


async def _skill_content(db: DB, kb: Knowledgebase, user: User, root: Data, manifest: Data) -> Data | None:
    try:
        row = (await _read(kb, [manifest]))[0]
    except KeyError as error:
        # A concurrent edit may have retired the selected immutable parts
        # between reading their SQL manifest and loading the body.
        if root != await _skill_root(kb, db):
            return None
        raise CommitError(503, "Compiled skill data unavailable") from error
    return row if await _live_skills(kb, user, db, root) else None


@router.head("/skills")
async def has_skill(db: DB, kb: Read, user: User) -> Response:
    root = await _skill_root(kb, db)
    return _probe(bool(root and await _live_skills(kb, user, db, root)))


async def _validate_skill_delete(request: Request, target: str | None) -> None:
    # Clearing a tree is only valid when the request carries no selector.
    if request.scope.get("query_string"):
        raise CommitError(422, "Use an exact skill path")
    if target is not None and any(not part.strip() or part in (".", "..") or "\\" in part or "\ufffd" in part or re.search(r"[\x00-\x1f\x7f-\x9f]", part) for part in target.split("/")):
        raise CommitError(422, "Use an exact skill path")
    async for chunk in request.stream():
        if chunk:
            raise CommitError(422, "Use an exact skill path")


@router.delete("/skills")
async def clear_skills(request: Request, db: DB, kb: Write) -> Data:
    await _validate_skill_delete(request, None)
    return success({"deleted": await delete_skills(db, kb, None)})


@router.delete("/skills/{skill_kwd:path}")
async def delete_skill_page(request: Request, db: DB, kb: Write, skill_kwd: str) -> Data:
    await _validate_skill_delete(request, skill_kwd)
    return success({"deleted": await delete_skills(db, kb, skill_kwd)})


@router.get("/skills")
async def skills(db: DB, kb: Read, user: User, response: Response, kwd: str = "") -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    root = await _skill_root(kb, db)
    row = await _skill_content(db, kb, user, root, root) if root else None
    if not row:
        return success({"kb_id": kb.id, "total": 0, "tree": [], "can_delete": False})
    tree, nodes, _ = skill_directory(row)
    if kwd:
        # A keyword identifies one exact page, not a prefix search.
        tree = [{**nodes[kwd], "children": []}] if kwd in nodes else []
    return success({"kb_id": kb.id, "total": len(tree) if kwd else len(nodes), "tree": tree, "can_delete": await can_write_dataset(db, kb.id, user)})


@router.get("/skills/{skill_kwd:path}")
async def skill(db: DB, kb: Read, skill_kwd: str, user: User, response: Response) -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    root = await _skill_root(kb, db)
    found = await db.scalar(select(Row.payload).where(*_scope(kb), Row.domain == "skill", Row.kind == "skill", Row.payload["skill_kwd"].astext == skill_kwd))
    if not root or not found:
        raise CommitError(404, "Skill not found")
    snapshot = await _skill_content(db, kb, user, root, root)
    if not snapshot:
        raise CommitError(404, "Skill not found")
    _, nodes, parents = skill_directory(snapshot)
    if skill_kwd not in nodes:
        raise CommitError(404, "Skill not found")
    row = await _skill_content(db, kb, user, root, found)
    if not row:
        raise CommitError(404, "Skill not found")
    if row["skill_kwd"] != skill_kwd or row["children_kwd"] != [child["kwd"] for child in nodes[skill_kwd]["children"]]:
        raise CommitError(503, "Inconsistent skill directory")
    return success(
        {
            "id": row["id"],
            "kb_id": kb.id,
            "kwd": skill_kwd,
            "title": nodes[skill_kwd]["title"],
            "content_md": row["md_with_weight"],
            "outlinks": row["children_kwd"],
            "inlinks": [parents[skill_kwd]] if skill_kwd in parents else [],
            "source_doc_ids": row["source_doc_ids"],
        }
    )


@router.get("/artifacts/topics", dependencies=[Depends(parse_pagination)])
async def list_wiki_topics(db: DB, kb: Read, page: PageQuery = 1, page_size: PageSizeQuery = 30) -> Data:
    # A topic-mode article can be the only page in a folder. Count it when
    # it cites visible documents, but never count a bare landing label.
    scope = _published_pages(kb)
    topic = Row.payload["topic_kwd"].astext
    page_type = Row.payload["page_type_kwd"].astext
    article = or_(page_type.in_(("concept", "entity")), and_(page_type == "topic", Row.payload["source_doc_ids"][0].astext.is_not(None)))
    counts = (
        select(topic.label("topic"), func.count().label("page_count"))
        .where(*scope, article, func.jsonb_typeof(Row.payload["topic_kwd"]) == "string", func.btrim(topic) != "")
        .group_by(topic)
        .subquery()
    )
    total = await db.scalar(select(func.count()).select_from(counts))
    if not total:
        return success({"total": 0, "items": []})
    landing = (
        select(topic.label("topic"), Row.payload["title_kwd"].astext.label("title"), Row.payload["slug_kwd"].astext.label("slug"))
        .where(*scope, page_type == "topic")
        .distinct(topic)
        .order_by(topic, Row.id)
        .subquery()
    )
    title = func.coalesce(func.nullif(landing.c.title, ""), counts.c.topic)
    slug = func.coalesce(func.nullif(func.regexp_replace(landing.c.slug, "^topic/", ""), ""), counts.c.topic)
    query = (
        select(counts.c.topic, title.label("title"), slug.label("slug"), counts.c.page_count)
        .outerjoin(landing, landing.c.topic == counts.c.topic)
        .order_by(counts.c.page_count.desc(), func.lower(title), counts.c.topic)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return success({"total": total, "items": [dict(row) for row in (await db.execute(query)).mappings()]})


@router.get("/artifacts", dependencies=[Depends(parse_pagination)])
async def artifacts(db: DB, kb: Read, user: User, response: Response, page: PageQuery = 1, page_size: PageSizeQuery = 30, page_type: str | None = None, topic: str | None = None) -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    query = select(Row.payload).where(*_published_pages(kb))
    if page_type and page_type.strip():
        query = query.where(Row.payload["page_type_kwd"].astext == page_type.strip())
    if topic and topic.strip():
        query = query.where(Row.payload["topic_kwd"].astext == topic.strip())
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    query = query.order_by(Row.payload["page_type_kwd"].astext, Row.payload["title_kwd"].astext, Row.id).offset((page - 1) * page_size).limit(page_size)
    manifests: list[Data] = list(await db.scalars(query))
    try:
        rows = await _read(kb, manifests)
    except KeyError as error:
        raise CommitError(409, "Wiki changed. Please refresh.") from error
    if not await dataset(db, kb.id, user) or manifests != list(await db.scalars(query)):
        raise CommitError(409, "Wiki changed. Please refresh.")
    return success({"total": total, "items": [page_payload(row, detail=False) for row in rows]})


async def _wiki_documents(db: DB, kb: Knowledgebase) -> set[str]:
    query = select(Row.payload).where(*_scope(kb), Row.domain == "wiki", Row.kind == WIKI_PAGE_COMPILE_KWD).order_by(Row.id)
    involved = set()
    rows = await db.stream_scalars(query.execution_options(yield_per=1000))
    async for batch in rows.partitions():
        pages = [item for item in batch if "source_doc_ids" in item]
        historical = [item for item in batch if "source_doc_ids" not in item and "parts" in item]
        if historical:
            try:
                pages.extend(await _read(kb, historical))
            except (KeyError, ValueError, RuntimeError) as exc:
                raise CommitError(503, "Wiki source records unavailable") from exc
            if historical != list(await db.scalars(query.where(Row.id.in_([item["id"] for item in historical])))):
                raise CommitError(409, "Wiki changed. Please refresh.")
        involved.update(source for page in pages for source in wiki_sources.identifiers(page.get("source_doc_ids")))
    return involved


@router.get("/artifacts/alteration")
async def compilation_alteration(db: DB, kb: Read, user: User, response: Response, kind: str = "wiki") -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    kind = (kind or "wiki").strip().lower()
    if kind not in {"wiki", "graph", "mindmap", "timeline", "tree"}:
        raise CommitError(400, "Expected wiki, graph, mindmap, timeline or tree.")
    resolved = structure_kind(kind) or kind
    accepted = {"tree", "page_index"} if kind == "tree" else {resolved}
    docs = list(await db.scalars(select(Document).where(Document.kb_id == kb.id, Document.status == "1")))
    selected = await db.run_sync(wiki_sources.template_bindings, kb, docs, accepted, user=user)
    involved = await _wiki_documents(db, kb) if kind == "wiki" else await structure_documents(db, kb, resolved)
    if not await dataset(db, kb.id, user):
        raise CommitError(409, "Dataset changed. Please refresh.")
    return success(wiki_sources.alteration({doc.id for doc in docs}, set(selected), involved))


@router.get("/artifacts/structure")
async def dataset_structure(db: DB, kb: Read, user: User, response: Response, kind: str = "", keywords: str = "") -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    resolved = structure_kind(kind)
    if not resolved:
        raise CommitError(400, "Expected graph, mindmap, timeline, session_graph or session_essence.")
    manifests, stale, sources = await visible_graph_sources(db, kb, resolved, user)
    ids = set(sources)
    names = await saved_template_names(db, kb.tenant_id, ids)
    try:
        templates = await graphs_service.display(_index(kb), kb, manifests, sources, names, keywords, aggregate=True)
    except KeyError as error:
        raise CommitError(409, "Structure changed. Please refresh.") from error
    except Exception as error:
        raise CommitError(503, "Compiled structure data unavailable") from error
    # Name a citation only through a currently readable document in this
    # dataset. Recheck the published generation after reading all names.
    citations = [source for graph in templates for item in [*graph["entities"], *graph["relations"]] for source in item.get("sources", [])]
    if citations:
        documents = {source["document_id"] for source in citations}
        permitted = {row["doc_id"] for group in sources.values() for row in group}
        if not documents.issubset(permitted):
            raise CommitError(409, "Structure sources changed. Please refresh.")
        query = select(Document.id, Document.name).where(Document.kb_id == kb.id, Document.status == "1", Document.run == TaskStatus.DONE.value, Document.id.in_(documents))
        labels = dict((await db.execute(query)).tuples().all())
        if set(labels) != documents:
            raise CommitError(409, "Structure sources changed. Please refresh.")
        for source in citations:
            source["document_name"] = labels[source["document_id"]]
    if not await dataset(db, kb.id, user) or (manifests, stale, sources) != await visible_graph_sources(db, kb, resolved, user):
        raise CommitError(409, "Structure changed. Please refresh.")
    published = {row["compilation_template_ids"][0] for row in manifests}
    for item in templates:
        if item["template_id"] not in published:
            item["document_preview"] = True
    return success({"kind": resolved, "templates": templates, "stale": stale, "can_write": await can_write_dataset(db, kb.id, user)})


@router.get("/artifacts/graph")
async def artifact_graph(request: Request, db: DB, kb: Read, user: User, response: Response, node: str = "", keywords: str = "", top_n: str | None = None) -> Data:
    if "topN" in request.query_params or len(request.query_params.getlist("top_n")) > 1 or (top_n is not None and not re.fullmatch(r"-?[0-9]{1,18}", top_n)):
        raise CommitError(400, "Use a single integer top_n")
    response.headers["Cache-Control"] = "private, no-store"
    query = select(Row.payload).where(*_published_pages(kb)).order_by(Row.payload["outlinks_int"].as_integer().desc().nulls_last(), Row.id)
    manifests = list(await db.scalars(query))
    try:
        graph = await thread_pool_exec(graphs_service.wiki_graph, _index(kb), manifests, node, keywords, int(top_n) if top_n is not None else None)
    except KeyError as error:
        raise CommitError(409, "Wiki changed. Please refresh.") from error
    except Exception as error:
        raise CommitError(503, "Wiki graph unavailable") from error
    if not await dataset(db, kb.id, user) or manifests != list(await db.scalars(query)):
        raise CommitError(409, "Wiki changed. Please refresh.")
    return success(graph)


async def _idle(db: DB, kb: Knowledgebase) -> None:
    if kb.wiki_task_id and await db.scalar(select(Task.id).where(Task.id == kb.wiki_task_id, Task.progress >= 0, Task.progress < 1)):
        raise CommitError(409, "Wiki compilation in progress")


async def _drain_wiki(db: DB, index: CompilationIndex) -> None:
    from api.db.services.compiled_output_service import drain_retired

    try:
        await drain_retired(db, index, wiki_sources.RETIRED)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        raise CommitError(503, "Wiki updated. Retired parts await cleanup.") from exc


@router.delete("/artifacts")
async def clear_artifacts(db: DB, kb: Write) -> Data:
    await _idle(db, kb)
    index = _index(kb)
    deleted = list(await db.scalars(delete(Row).where(*_scope(kb), Row.domain == "wiki").returning(Row.payload)))
    counts: dict[str, int] = {}
    for entry in deleted:
        kind = entry["compile_kwd"]
        counts[kind] = counts.get(kind, 0) + 1
    await db.run_sync(wiki_sources.stage, kb.tenant_id, kb.id, deleted)
    await db.commit()
    await _drain_wiki(db, index)
    return success({"deleted": counts})


async def _page(db: DB, kb: Knowledgebase, page_type: str, slug: str) -> Row:
    full = f"{page_type}/{slug}"
    if any(not part.strip() or part in (".", "..") or "\\" in part for part in full.split("/")):
        raise CommitError(400, "Invalid Wiki page path")
    row = await db.scalar(select(Row).where(*_published_pages(kb), Row.payload["page_type_kwd"].astext == page_type, Row.payload["slug_kwd"].astext == full).execution_options(populate_existing=True))
    if not row:
        raise CommitError(404, "Wiki page not found")
    return row


@router.get("/artifacts/{page_type}/{slug:path}")
async def artifact(db: DB, kb: Read, user: User, response: Response, page_type: str, slug: str) -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    manifest = (await _page(db, kb, page_type, slug)).payload
    try:
        page = (await _read(kb, [manifest]))[0]
    except KeyError as error:
        raise CommitError(409, "Wiki changed. Please refresh.") from error
    if not await dataset(db, kb.id, user) or (await _page(db, kb, page_type, slug)).payload != manifest:
        raise CommitError(409, "Wiki changed. Please refresh.")
    return success({**page_payload(page), "can_edit": await can_write_dataset(db, kb.id, user)})


class PageEdit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    content_md: str = Field(max_length=2_000_000)
    title: str | None = Field(default=None, max_length=512)
    comments: str | None = Field(default=None, max_length=4096)


@router.put("/artifacts/{page_type}/{slug:path}")
async def edit_artifact(db: DB, kb: Write, user: User, page_type: str, slug: str, body: PageEdit) -> Data:
    from core.advanced_rag.knowlege_compile.wiki import _wiki_extract_summary, _wiki_transform_links

    await _idle(db, kb)
    row = await _page(db, kb, page_type, slug)
    index = _index(kb)
    prior = row.payload
    page = (await _read(kb, [prior]))[0]
    old = page["content_with_weight"]
    rendered, links = _wiki_transform_links(body.content_md, kb.id)
    if old != rendered:
        page = {
            **{k: v for k, v in page.items() if not k.endswith("_vec")},
            "content_with_weight": rendered,
            "summary_with_weight": _wiki_extract_summary(rendered),
            "outlinks_kwd": links,
            "outlinks_int": len(links),
        }
        from api.db.joint_services.tenant_model_service import build_default_bundle_async, build_named_bundle_async
        from api.db.services.llm_service import llm_bundle_scope
        from core.advanced_rag.knowlege_compile._common import encode

        async with llm_bundle_scope():
            reference = kb.tenant_embd_id or kb.embd_id
            model = await build_named_bundle_async(kb.tenant_id, "embedding", reference) if reference else await build_default_bundle_async(kb.tenant_id, "embedding")
            vector = (await encode(model, [page["title_kwd"] + " " + page["summary_with_weight"]]))[0]
        if not len(vector):
            raise CommitError(503, "No page embedding returned")
        page[f"q_{len(vector)}_vec"] = [float(x) for x in vector]
        page["manual_edit"] = True
        key = (kb.tenant_id, kb.id, row.id)
        manifests = await thread_pool_exec(index.write, [page])
        try:
            if not await can_write_dataset(db, kb.id, user) or (await _page(db, kb, page_type, slug)).payload != prior:
                raise CommitError(409, "Wiki changed. Please refresh.")
            if "input_document_ids" in prior:
                manifests[0]["input_document_ids"] = prior["input_document_ids"]
            await db.run_sync(wiki_sources.stage, kb.tenant_id, kb.id, [prior])
            row.payload = manifests[0]
            db.add(page_version(kb.tenant_id, kb.id, old, page, user, body.title or "Edit Wiki page", body.comments or ""))
            await db.commit()
        except BaseException:
            await db.rollback()
            visible = await db.get(Row, key)
            if not visible or visible.payload != manifests[0]:
                await thread_pool_exec(index.remove, manifests)
            raise
        await _drain_wiki(db, index)
    return success({**page_payload(page), "can_edit": True})


async def _document(db: DB, kb: Knowledgebase, document_id: str) -> None:
    if not await db.scalar(select(Document.id).where(Document.id == document_id, Document.kb_id == kb.id, Document.status == "1")):
        raise CommitError(404, "Document not found")


@router.get("/documents/{document_id}/structure/graph")
async def structure(db: DB, kb: Read, document_id: str, user: User, response: Response, keywords: str = "") -> Data:
    response.headers["Cache-Control"] = "private, no-store"
    match = and_(Row.domain == "raptor", Row.kind == "raptor_graph")
    if document_id != GRAPH_RAPTOR_FAKE_DOC_ID:
        await _document(db, kb, document_id)
        match = or_(match, and_(Row.domain == "structure", Row.kind != "dataset_nav", Row.payload["knowledge_graph_kwd"].astext.in_(("graph", "entity", "relation"))))
    query = select(Row.payload).where(*_scope(kb), Row.doc_id == document_id, match).order_by(Row.domain == "raptor", Row.payload["template_order"].as_integer(), Row.id)
    snapshot = list(await db.scalars(query))
    structures = []
    sources: dict[str, list[Data]] = {}
    for row in snapshot:
        if row.get("doc_id") != document_id or row.get("kb_id", kb.id) != kb.id or row.get("tenant_id", kb.tenant_id) != kb.tenant_id:
            raise CommitError(409, "Invalid graph scope")
        if row["compile_kwd"] == "raptor_graph" or row.get("knowledge_graph_kwd") == "graph":
            structures.append(row)
        elif row["compile_kwd"] != "dataset_nav":
            sources.setdefault(graphs_service.template_id(row), []).append(row)
    names = await saved_template_names(db, kb.tenant_id, {key for r in snapshot for key in r.get("compilation_template_ids", [])})
    try:
        templates = await graphs_service.display(_index(kb), kb, structures, sources, names, keywords, aggregate=False)
    except KeyError as error:
        raise CommitError(409, "Structure changed. Please refresh.") from error
    except Exception as error:
        raise CommitError(503, "Compiled structure data unavailable") from error
    legacy = {graphs_service.template_id(r) for r in structures if is_page_index(r.get("compilation_template_kind_kwd")) and not r.get("page_index_ordered")}
    if any(t["template_id"] in legacy for t in templates):
        fields = ["doc_id", "available_int", "knowledge_graph_kwd", "raptor_kwd", "toc_kwd", "compile_kwd"]
        chunks = await thread_pool_exec(settings.retriever.chunk_list, document_id, kb.tenant_id, [kb.id], fields=fields, sort_by_position=True, retrieve_all=True)
        legacy_order = [c["id"] for c in chunks if c.get("doc_id") == document_id and c.get("available_int", 1) == 1 and not any(c.get(key) for key in fields[2:])]
        for graph in templates:
            if graph["template_id"] in legacy:
                order_page_index(graph, legacy_order)
    if document_id != GRAPH_RAPTOR_FAKE_DOC_ID:
        await _document(db, kb, document_id)
    if not await dataset(db, kb.id, user) or snapshot != list(await db.scalars(query)):
        raise CommitError(409, "Structure changed. Please refresh.")
    return success({"templates": templates})


class DeleteStructure(BaseModel):
    template_id: str = Field(min_length=1, max_length=128)


@router.delete("/documents/{document_id}/structure/graph")
async def remove_structure(db: DB, kb: Write, document_id: str, template_id: str | None = None, body: DeleteStructure | None = None) -> Data:
    key = body.template_id if body else template_id
    if document_id != GRAPH_RAPTOR_FAKE_DOC_ID:
        await _document(db, kb, document_id)
    elif key != "raptor":
        raise CommitError(404, "Document not found")
    if not key or (template_id and key != template_id):
        raise CommitError(400, "Expected one template ID")
    index = _index(kb)
    if key == "raptor":
        match = and_(Row.domain == "raptor", Row.kind == "raptor_graph")
    else:
        match = and_(Row.domain == "structure", Row.payload["compilation_template_ids"].contains([key]))
    rows = list(await db.scalars(delete(Row).where(*_scope(kb), Row.doc_id == document_id, match).returning(Row.payload)))
    if any(r["compile_kwd"] == "dataset_nav" for r in rows):
        ancestors = delete(Row).where(*_scope(kb), Row.domain == "structure", Row.kind == "dataset_nav", Row.payload["doc_ids_kwd"].contains([document_id]))
        rows.extend(await db.scalars(ancestors.returning(Row.payload)))
    await db.commit()
    await thread_pool_exec(index.remove, rows)
    return success({"deleted": len(rows)})
