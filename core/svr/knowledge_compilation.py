"""Compile a complete document or dataset outside the source index transaction."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import numpy as np
import xxhash
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, Document, Knowledgebase, Task
from api.db.joint_services.tenant_model_service import build_default_bundle_async, build_named_bundle_async
from api.db.services import wiki_sources
from api.db.services.compilation_task_service import NavigationConflict, last_shard, publish
from api.db.services.compilation_template_group_service import resolve_templates, template_mode
from api.db.services.task_service import has_canceled
from common import settings
from common.exceptions import TaskCanceledException
from common.misc_utils import thread_pool_exec
from core.advanced_rag.knowlege_compile import dataset_nav, structure, wiki, wiki_incremental
from core.advanced_rag.knowlege_compile._common import bounded_map, encode, stable_row_id
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor
from core.advanced_rag.knowlege_compile.runner import StructureInput, run_structure_compile_over_batches
from core.advanced_rag.knowlege_compile.tree_projection import project_tree
from core.svr.dataset_skill_generator import generate_skills
from core.utils.compilation_store import CompilationStore

Row = dict[str, Any]


def check_task(task: Row) -> None:
    if has_canceled(task["id"]):
        raise TaskCanceledException("Compilation cancelled")


def load_chunks(tenant: str, kb: str, doc: str, vector_fields: tuple[str, ...] = ()) -> list[Row]:
    fields = ["doc_id", "content_with_weight", "available_int", "knowledge_graph_kwd", "raptor_kwd", "toc_kwd", "compile_kwd"]
    fields.extend(vector_fields)
    rows = settings.retriever.chunk_list(doc, tenant, [kb], fields=fields, sort_by_position=True, retrieve_all=True)
    chunks = []
    for row in rows:
        if (
            row.get("doc_id") != doc
            or row.get("available_int", 1) != 1
            or not row.get("content_with_weight")
            or any(row.get(k) for k in ("knowledge_graph_kwd", "raptor_kwd", "toc_kwd", "compile_kwd"))
        ):
            continue
        chunks.append({"id": row["id"], "doc_id": doc, "content_with_weight": row["content_with_weight"], **{field: row[field] for field in vector_fields if row.get(field) is not None}})
    if not chunks:
        raise ValueError("No available source chunks for compilation")
    return chunks


def tree_graph(tree: Row) -> Row:
    entities = []
    relations = []

    def visit(node: Row, parent: str | None) -> None:
        title = node.get("title") or ""
        entities.append({"name": title, "description": node.get("description", title), "type": "tree_node", "source_chunk_ids": node.get("source_chunk_ids", []), "mention_count": 1})
        if node.get("rechunked_chunk_id"):
            entities[-1]["rechunked_chunk_id"] = node["rechunked_chunk_id"]
        if parent is not None and parent != title:
            relations.append({"from": parent, "to": title, "type": "child"})
        for child in node.get("children", []):
            visit(child, title)

    visit(tree, None)
    return {"entities": entities, "relations": relations}


async def tree_derivatives(store: CompilationStore, source: Row, tree: Row, key: str, rechunk: bool, embedding: Any) -> None:
    """Retain original source IDs and use the first tree for document navigation."""
    doc = source["id"]
    binding = {"doc_id": doc, "compilation_template_ids": [key]}
    summary = dataset_nav._extract_root_summary_from_tree(tree)
    if summary:
        source.setdefault("navigation", (key, summary))
    if not rechunk:
        return
    merged = []

    def visit(node: Row) -> None:
        children = node.get("children") or []
        if any(child.get("children") for child in children):
            for child in children:
                visit(child)
            return
        selected = {cid for n in [node, *children] for cid in n.get("source_chunk_ids", [])}
        chunks = [c for c in source["chunks"] if c["id"] in selected]
        if not chunks:
            return
        ids = [c["id"] for c in chunks]
        identifier = stable_row_id("tree_chunk", doc, key, *ids)
        for item in [node, *children]:
            item["rechunked_chunk_id"] = identifier
        merged.append(
            {
                **binding,
                "id": identifier,
                "compile_kwd": "tree_chunk",
                "rechunk_kwd": "tree",
                "rechunked_from_template_id": key,
                "rechunked_from_chunk_ids": ids,
                "source_chunk_ids": ids,
                "content_with_weight": "\n\n".join(c["content_with_weight"] for c in chunks),
            }
        )

    visit(tree)
    vectors = await encode(embedding, [r["content_with_weight"] for r in merged])
    for row, vector in zip(merged, vectors, strict=True):
        if not len(vector):
            raise ValueError("Empty tree chunk embedding")
        row[f"q_{len(vector)}_vec"] = [float(value) for value in vector]
    store.insert(merged, store.kb_id, store.kb_id)


async def synthesize_graph(store: CompilationStore, source: Row, task: Row, template: Row, chat: Any, embedding: Any) -> None:
    """Plan from this template's merged graph. Wiki checkpoints are KB-wide, so keep them private."""
    key, kb, tenant = template["id"], store.kb_id, store.tenant_id
    config = template["config"]["synthesis"]
    (graph,) = (r for r in store.rows.values() if r.get("knowledge_graph_kwd") == "graph" and r.get("compilation_template_ids") == [key] and r["doc_id"] == source["id"])
    reduced = json.loads(graph["content_with_weight"])
    for entity in reduced["entities"]:
        entity["chunk_ids"] = entity.get("source_chunk_ids", [])
    if not reduced["entities"]:
        return
    workspace = CompilationStore(tenant, kb, source["chunks"], [])
    with workspace.activate():
        await wiki._wiki_persist_reduce(reduced, tenant, kb)
        check_task(task)
        plan = await wiki.wiki_plan_from_reduction(chat, embedding, tenant, kb, kb_name=source["name"])
        check_task(task)
        if not plan.get("pages"):
            raise ValueError("No synthesis pages planned for the compiled entities")
        pages = await wiki.wiki_refine_from_plan(chat, embedding, tenant, kb, example=config["example"])
    check_task(task)
    if sorted(p["slug"] for p in pages) != sorted(p["slug"] for p in plan["pages"]) or len({p["slug"] for p in pages}) != len(pages):
        raise ValueError("Incomplete synthesis")
    # Slugs are resolved at KB level. Two sessions can discuss the same entity.
    suffix = stable_row_id(source["id"], key)
    slugs = {p["slug"]: f"{p['slug']}-{suffix}" for p in pages}
    vectors = await encode(embedding, [p["content_md_rendered"] for p in pages])
    for page, vector in zip(pages, vectors, strict=True):
        chunks = page.get("source_chunk_ids")
        if not chunks or not set(chunks).issubset(workspace.sources) or not page["content_md_rendered"].strip() or not len(vector):
            raise ValueError("Missing synthesis content, vector or source")
        kind = config.get("compile_kwd", "artifact_page")
        links = [slugs.get(link, link) for link in page.get("outlinks", [])]
        content = page["content_md_rendered"]
        for link in page.get("outlinks", []):
            if link in slugs:
                content = content.replace(f"](artifact/{kb}/{link})", f"](artifact/{kb}/{slugs[link]})")
        row = {
            "id": stable_row_id(kb, source["id"], key, kind, page["slug"]),
            "doc_id": source["id"],
            "compile_kwd": kind,
            "compilation_template_ids": [key],
            "slug_kwd": slugs[page["slug"]] if kind == "artifact_page" else page["slug"],
            "outlinks_kwd": links,
            "outlinks_int": len(links),
            "summary_with_weight": page.get("summary", ""),
            "entity_names_kwd": page.get("entity_names", []),
            "title_kwd": page["title"],
            "page_type_kwd": page["page_type"],
            "content_with_weight": content,
            "source_chunk_ids": chunks,
            "source_doc_ids": [source["id"]],
            f"q_{len(vector)}_vec": [float(x) for x in vector],
        }
        store.insert([row], kb, kb)


async def compile_structure(store: CompilationStore, source: Row, task: Row, bundles: dict[str, Any], embedding: Any, progress: Callable[[str], None] | None = None) -> None:
    jobs: list[StructureInput] = []
    for template in source["templates"]:
        if template["kind"] == "wiki":
            continue
        check_task(task)
        config = template["config"]
        chat = bundles[template["id"]]
        key = template["id"]
        chunks = source["chunks"]
        if "pipeline_chunk_ids" in template:
            indexed = {row["id"]: row for row in chunks}
            if not indexed.keys() >= set(template["pipeline_chunk_ids"]):
                raise TaskCanceledException("Pipeline source chunks changed")
            chunks = [indexed[cid] for cid in template["pipeline_chunk_ids"]]
        if template["kind"] == "tree":
            chunks = [row for row in chunks if row["content_with_weight"].strip()]
            texts = {row["id"]: row["content_with_weight"] for row in chunks}
            if not chunks or len(texts) != len(chunks):
                raise ValueError("Tree requires distinct, non-empty source chunks")
            cfg = config.get("raptor", {})
            raptor = Raptor(
                cfg.get("max_cluster", 64),
                chat,
                embedding,
                cfg.get("prompt", "Summarize the following:\n{cluster_content}"),
                cfg.get("max_token", 512),
                clustering_method="ahc",
                tree_order=cfg.get("tree_order", 4),
                max_errors=cfg.get("max_errors", 3),
            )
            vectors = []
            for row in chunks:
                keys = [k for k in row if re.fullmatch(r"q_[0-9]+_vec", k) and row[k] is not None]
                if len(keys) > 1:
                    raise ValueError("Multiple tree source embedding models")
                if keys:
                    vector = np.asarray(row[keys[0]], dtype=np.float64)
                    if vector.ndim != 1 or not len(vector) or keys[0] != f"q_{len(vector)}_vec" or not np.isfinite(vector).all():
                        raise ValueError("Invalid tree source embedding")
                    if vectors and len(vectors[0]) != len(vector):
                        raise ValueError("Inconsistent tree source dimensions")
                    vectors.append(vector)
            if len(vectors) != len(chunks):
                vectors = await encode(embedding, list(texts.values()))
            inputs = [(text, vector, [cid]) for (cid, text), vector in zip(texts.items(), vectors, strict=True)]
            tree = await raptor(inputs, cfg.get("random_seed", 0), task_id=task["id"], is_tree=True)
            if len(inputs) == 1:
                tree = {"title": inputs[0][0], "description": inputs[0][0], "source_chunk_ids": [inputs[0][2][0]]}
            if not isinstance(tree, dict):
                raise ValueError("Tree compilation did not produce a root")
            tree = await project_tree(tree, chat)
            await tree_derivatives(store, source, tree, key, bool(cfg.get("rechunk")), embedding)
            graph = tree_graph(tree)
            await structure._struct_upsert_tree_graph_rows(graph, store.tenant_id, store.kb_id, source["id"], embedding, key)
            check_task(task)
            await structure._struct_upsert_graph_json(graph, store.tenant_id, store.kb_id, source["id"], "tree", key)
        else:
            jobs.append(StructureInput(template, chunks, chat, template.get("pipeline_language") or task["language"]))

    await run_structure_compile_over_batches(jobs, embedding, store.tenant_id, store.kb_id, source["id"], lambda: has_canceled(task["id"]), progress)
    page_summaries: list[tuple[str, str]] = []
    for order, template in enumerate(source["templates"]):
        if template["kind"] == "wiki":
            continue
        check_task(task)
        key = template["id"]
        if template["kind"] != "tree" and template["config"].get("synthesis", {}).get("enabled"):
            await synthesize_graph(store, source, task, template, bundles[key], embedding)
        for row in store.rows.values():
            if row.get("compilation_template_ids") == [key]:
                row.update(template_name=template["name"], template_order=order, compilation_template_kind_kwd=template["kind"])
                if row.get("knowledge_graph_kwd") == "graph" and structure.is_page_index(template["kind"]):
                    graph = json.loads(row["content_with_weight"])
                    structure.order_page_index(graph, [chunk["id"] for chunk in source["chunks"]])
                    row.update(content_with_weight=json.dumps(graph, ensure_ascii=False), page_index_ordered=True)
                    if summary := dataset_nav.page_index_summary(graph):
                        page_summaries.append((key, summary))
    if page_summaries and "navigation" not in source:
        source["navigation"] = (page_summaries[0][0], "\n\n".join(text for _, text in page_summaries))
        source["navigation_templates"] = [key for key, _ in page_summaries]


WIKI_PAGE_TOPIC_COMPILE_KWD = "wiki_page_topic"


def _wiki_topic_from_page(page: Row, fallback: str = "") -> str:
    for key in ("topic", "title", "page_type"):
        value = page.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback.strip()


def _wiki_topic_slug(topic: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")
    if not slug:
        slug = xxhash.xxh64(topic.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return f"topic/{slug[:80]}"


def wiki_template(doc: Row) -> Row:
    return next(t for t in doc["templates"] if t["kind"] == "wiki")


WIKI_MODEL_CONCURRENCY = 20
WIKI_MODEL_PENDING = 25


async def compile_wiki(store: CompilationStore, sources: list[Row], task: Row, bundles: dict[str, Any], embedding: Any, name: str, description: str) -> None:
    if not sources:
        raise ValueError("No Wiki source documents")
    pool = structure.LLMCallPool(WIKI_MODEL_CONCURRENCY, max_pending=WIKI_MODEL_PENDING)
    first = wiki_template(sources[0])
    mode = template_mode(first["config"])
    if any(template_mode(wiki_template(doc)["config"]) != mode for doc in sources):
        raise ValueError("All documents in a Wiki must use the same mode")
    writers: dict[str, wiki_incremental.Writer] = {}
    for doc in sources:
        config = wiki_template(doc)["config"]
        writer = pool.wrap(bundles[doc["id"]], priority=10)
        for chunk in doc["chunks"]:
            cid = chunk["id"]
            if not cid or cid in writers:
                raise ValueError("Missing or ambiguous Wiki chunk")
            writers[cid] = (writer, config.get("example"), config.get("instruction"))
    active = {doc["id"] for doc in sources}
    stale = [row["id"] for row in store.rows.values() if row["compile_kwd"] == wiki.WIKI_MAP_COMPILE_KWD and row["doc_id"] not in active]
    if stale:
        store.delete({"id": stale}, store.kb_id, store.kb_id)
    space = wiki_incremental.model_identity(embedding)

    async def map_document(doc: Row) -> None:
        check_task(task)
        template = wiki_template(doc)
        chat = bundles[doc["id"]]
        stamp = wiki_incremental.fingerprint(template["id"], mode, template.get("pipeline_model"), doc.get("llm_id"), wiki_incremental.model_identity(chat), space)
        # Compare all chunks of a document once. A partial input would cause
        # the resume sweep to drop this document's other batches.
        await wiki.wiki_map_from_chunks(
            doc["chunks"],
            pool.wrap(chat, priority=20),
            embedding,
            doc["id"],
            store.tenant_id,
            store.kb_id,
            language=task["language"],
            parser_config=template["config"],
            template_signature=stamp,
            batch_size_cap=8,
            window_fraction=0.5,
            max_workers=6,
        )
        check_task(task)

    await bounded_map(sources, WIKI_MODEL_CONCURRENCY, map_document)
    args = (pool.wrap(bundles[sources[0]["id"]], priority=10), embedding, store.tenant_id, store.kb_id)
    check_task(task)
    await wiki.wiki_reduce_from_extracts(*args, mode=mode)
    check_task(task)
    plan = await wiki.wiki_plan_from_reduction(*args, kb_name=name, kb_description=description, mode=mode, writers=writers)
    check_task(task)
    pages = await wiki.wiki_refine_from_plan(*args, max_workers=WIKI_MODEL_CONCURRENCY, writers=writers)
    slugs = {page["slug"] for page in pages}
    if not pages or len(slugs) != len(pages) or len(slugs) != len(plan.get("pages", [])) or slugs != {p.get("slug") for p in plan["pages"]}:
        raise ValueError("Incomplete Wiki compilation")
    prior = {r.get("slug_kwd"): r for r in store.rows.values() if r["compile_kwd"] == "wiki_page"}
    stale = [r["id"] for r in store.rows.values() if r["compile_kwd"] == wiki.WIKI_DRAFT_COMPILE_KWD and r["wiki_slug_kwd"] not in slugs]
    if stale:
        store.delete({"id": stale}, store.kb_id, store.kb_id)
    retained: dict[str, Row] = {}
    titles = {p["slug"]: p["title"] for p in pages}
    for page in pages:
        old = prior.get(page["slug"])
        if not old or not page.get("_stamp") or old.get("input_hash_kwd") != page["_stamp"]:
            continue
        if old.get("manual_edit"):
            body, links = wiki._wiki_transform_links(old["content_with_weight"], store.kb_id, page_titles=titles, valid_slugs=slugs)
            page.update(content_md_rendered=body, outlinks=links, summary=wiki._wiki_extract_summary(body), manual_edit=True)
        if old["content_with_weight"] == page["content_md_rendered"] and old["outlinks_kwd"] == page["outlinks"]:
            retained[page["slug"]] = old
    changed = [p for p in pages if p["slug"] not in retained]
    vectors = await encode(embedding, [p["title"] + " " + p.get("summary", "") for p in changed])
    check_task(task)
    store.delete({"compile_kwd": "wiki_page"}, store.kb_id, store.kb_id)
    store.delete({"compile_kwd": WIKI_PAGE_TOPIC_COMPILE_KWD}, store.kb_id, store.kb_id)
    topics: set[str] = set()
    for page, vector in zip(changed, vectors, strict=True):
        slug = page["slug"]
        if not slug or not page["content_md_rendered"] or not len(vector):
            raise ValueError("Missing Wiki page data")
        links = page.get("outlinks", [])
        row = {
            "id": stable_row_id(store.kb_id, slug),
            "doc_id": store.kb_id,
            "compile_kwd": "wiki_page",
            "slug_kwd": slug,
            "title_kwd": page["title"],
            "page_type_kwd": page["page_type"],
            "content_with_weight": page["content_md_rendered"],
            "summary_with_weight": page.get("summary", ""),
            "entity_names_kwd": page.get("entity_names", []),
            "outlinks_kwd": links,
            "outlinks_int": len(links),
            "related_kb_pages_kwd": page.get("related_kb_pages", []),
            "source_chunk_ids": page.get("source_chunk_ids", []),
            "source_doc_ids": page.get("source_doc_ids", []),
            f"q_{len(vector)}_vec": [float(x) for x in vector],
        }
        row["input_hash_kwd"] = page.get("_stamp", "")
        if page.get("manual_edit"):
            row["manual_edit"] = True
        retained[slug] = row
    for page in pages:
        slug = page["slug"]
        row = retained[slug]
        row["topic_kwd"] = _wiki_topic_from_page(page, slug)
        topics.add(row["topic_kwd"])
        store.insert([row], store.kb_id, store.kb_id)
    # Publish folders and their pages together, dropping folders with no remaining pages.
    for topic in sorted(topics):
        folder = {
            "id": stable_row_id(store.kb_id, WIKI_PAGE_TOPIC_COMPILE_KWD, topic),
            "doc_id": store.kb_id,
            "compile_kwd": WIKI_PAGE_TOPIC_COMPILE_KWD,
            "topic_kwd": topic,
            "title_kwd": topic,
            "slug_kwd": _wiki_topic_slug(topic),
            "content_with_weight": topic,
        }
        store.insert([folder], store.kb_id, store.kb_id)


async def run_compilation(db: Session, task: Row, domain: str, *, pipeline_templates: list[Row] | None = None, shard_ready: bool = False, progress: Callable[[str], None] | None = None) -> None:
    check_task(task)
    kb_id, tenant = task["kb_id"], task["tenant_id"]
    if domain == "structure" and not shard_ready and not last_shard(db, task):
        return
    kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == kb_id, Knowledgebase.tenant_id == tenant, Knowledgebase.status == "1"))
    if kb is None or (domain != "structure" and getattr(kb, f"{domain}_task_id") != task["id"]):
        raise TaskCanceledException("Dataset binding no longer valid")
    ids = [task["doc_id"]] if domain == "structure" else task["doc_ids"]
    docs = list(db.scalars(select(Document).where(Document.kb_id == kb_id, Document.id.in_(ids), Document.status == "1").order_by(Document.id)))
    selected = wiki_sources.bindings(db, kb, docs) if domain == "wiki" else {}
    if domain == "wiki":
        current = db.get(Task, task["id"])
        if current is None or set(selected) != set(ids) or (current.digest and current.digest != wiki_sources.digest(selected)):
            raise TaskCanceledException("Wiki inputs no longer current")
    sources: list[Row] = []
    for doc in docs:
        templates = [selected[doc.id].template] if domain == "wiki" else resolve_templates(db, tenant, doc.parser_config) if domain == "structure" else []
        sources.append({"id": doc.id, "name": doc.name, "update_time": doc.update_time, "templates": templates, "llm_id": doc.parser_config.get("llm_id")})
    if len(sources) != len(ids) or not ids:
        raise ValueError("Invalid or unavailable document selection")
    name, description, embedding_id = kb.name, kb.description or "", kb.tenant_embd_id or kb.embd_id
    previous: list[Row] = []
    if domain == "wiki":
        previous = list(db.scalars(select(CompilationRow.payload).where(CompilationRow.tenant_id == tenant, CompilationRow.kb_id == kb_id, CompilationRow.domain == domain)))
    db.commit()
    if domain == "structure" and pipeline_templates:
        source = sources[0]
        source["bound_templates"] = source["templates"]
        by_id = {template["id"]: template for template in source["templates"]}
        by_id.update({template["id"]: template for template in pipeline_templates})
        source["templates"] = list(by_id.values())
    if domain == "structure" and all(t["kind"] == "wiki" for t in sources[0]["templates"]):
        return
    from core.utils.compilation_index import CompilationIndex

    index = CompilationIndex(tenant, kb_id, name)
    for source in sources:
        vector_fields: tuple[str, ...] = ()
        if index.native and any(t["kind"] == "tree" for t in source["templates"]):

            def source_vectors() -> tuple[str, ...]:
                schema = index.store.get_client().describe_collection(index.collection)
                return tuple(f["name"] for f in schema["fields"] if re.fullmatch(r"q_[0-9]+_vec", f["name"]))

            vector_fields = await thread_pool_exec(source_vectors)
        source["chunks"] = await thread_pool_exec(load_chunks, tenant, kb_id, source["id"], vector_fields)
    embedding = (
        await build_named_bundle_async(tenant, "embedding", embedding_id, lang=task["language"]) if embedding_id else await build_default_bundle_async(tenant, "embedding", lang=task["language"])
    )
    bundles: dict[str, Any] = {}
    resolved: dict[str, Any] = {}
    for source in sources:
        for template in source["templates"]:
            if (domain == "wiki") != (template["kind"] == "wiki"):
                continue
            ref = template["config"].get("llm_id") or template.get("pipeline_model") or source["llm_id"]
            options = {"lang": template.get("pipeline_language") or task["language"], **template.get("pipeline_options", {})}
            key = wiki_incremental.fingerprint(template["id"], ref, options)
            if key not in resolved:
                resolved[key] = await build_named_bundle_async(tenant, "chat", ref, **options) if ref else await build_default_bundle_async(tenant, "chat", **options)
            bundles[source["id"] if domain == "wiki" else template["id"]] = resolved[key]
    signature = stable_row_id(json.dumps([task["language"], embedding_id, name, description, [(s["id"], s["llm_id"], s["templates"]) for s in sources]], sort_keys=True))
    if previous:
        complete = await thread_pool_exec(index.reusable, previous)
        previous = await thread_pool_exec(index.read, [r for r in previous if r["id"] in complete])
    store = CompilationStore(tenant, kb_id, [chunk for s in sources for chunk in s["chunks"]], previous, index=index)
    with store.activate():
        if domain == "structure":
            await compile_structure(store, sources[0], task, bundles, embedding, progress)
        elif domain == "skill":
            chat = await build_default_bundle_async(tenant, "chat", lang=task["language"])
            store.insert(await generate_skills(kb_id, sources, chat, embedding, lambda: has_canceled(task["id"])), kb_id, kb_id)
        else:
            await compile_wiki(store, sources, task, bundles, embedding, name, description)
    check_task(task)
    rows = [{**row, "input_signature": signature} for row in store.rows.values()]
    if domain != "structure" or "navigation" not in sources[0]:
        publish(db, task, domain, rows, sources)
        return

    source = sources[0]
    key, summary = source["navigation"]
    # Embedding and LLM calls stay outside the SQL publication lock. On a
    # concurrent change retry only the navigation delta, never the RAPTOR job.
    scope = (CompilationRow.tenant_id == tenant, CompilationRow.kb_id == kb_id, CompilationRow.domain == "structure", CompilationRow.kind == "dataset_nav")
    for attempt in range(4):
        check_task(task)
        manifests = list(db.scalars(select(CompilationRow.payload).where(*scope)))
        db.commit()
        nav_index = CompilationIndex(tenant, kb_id, name)
        try:
            old = await thread_pool_exec(nav_index.read, manifests)
        except KeyError:
            if attempt == 3 or {m["id"]: m for m in manifests} == {m["id"]: m for m in db.scalars(select(CompilationRow.payload).where(*scope))}:
                raise
            db.rollback()
            continue
        source["nav_snapshot"] = {m["id"]: m for m in manifests}
        previous_rows = {r["id"]: r for r in old}
        nav = CompilationStore(tenant, kb_id, [], [dataset_nav.normalize_navigation_row(r) for r in old], index=nav_index)
        with nav.activate():
            await dataset_nav.upsert_dataset_nav_doc(tenant, kb_id, source["id"], summary, embedding, bundles[key])
            leaf = nav.rows[dataset_nav._nav_doc_id(source["id"])]
            nav.rows[leaf["id"]] = {**leaf, "compilation_template_ids": source.get("navigation_templates", [key])}
            changed = {k for k in previous_rows.keys() | nav.rows.keys() if previous_rows.get(k) != nav.rows.get(k)}
            source["nav_changed"] = sorted(changed)
            delta = [r for k, r in nav.rows.items() if k in changed or r["doc_id"] == source["id"]]
        check_task(task)
        try:
            publish(db, task, domain, [*rows, *delta], sources)
            return
        except NavigationConflict:
            db.rollback()
            if attempt == 3:
                raise
