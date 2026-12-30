"""Fold published document entities by template without calling extraction models again."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import datetime
from itertools import batched
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase, Task
from api.db.joint_services.tenant_model_service import detached_bundle, get_model_config_by_id, get_model_config_by_type_and_name, get_tenant_default_model_by_type
from api.db.services import dataset_structure_service as structures
from api.db.services.llm_service import LLMBundle
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID, has_canceled
from common.exceptions import TaskCanceledException
from common.token_utils import truncate_for_embedding
from core.advanced_rag.knowlege_compile._common import stable_row_id, tokenize_for_search
from core.advanced_rag.knowlege_compile.structure import _mention_count, _struct_graph_entity, _struct_graph_relation
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]


def _merge_source(target: Data, row: Data) -> None:
    sources = target.setdefault("sources", {})
    chunks = sources.setdefault(row["doc_id"], {})
    ids = row.get("source_chunk_ids") or []
    for key in [ids] if isinstance(ids, str) else ids:
        if isinstance(key, str) and key and key != "-1":
            chunks[key] = None


def _finish_source(target: Data) -> None:
    sources = target.pop("sources")
    target["source_doc_ids"] = list(sources)
    target["source_chunk_ids"] = list(dict.fromkeys(key for keys in sources.values() for key in keys))
    target["sources"] = [{"document_id": doc, "chunk_ids": list(ids)} for doc, ids in sources.items()]


def _alias(index: dict[str, str | None], value: Any, name: str) -> None:
    if isinstance(value, str) and (term := value.strip().casefold()):
        # Only an unambiguous spelling may identify an endpoint.
        if index.setdefault(term, name) != name:
            index[term] = None


def _merge_items(rows: Iterable[Data]) -> Iterator[tuple[str, str, tuple[str, ...], Data]]:
    """Fold one template. Keep source references and canonical fields, never input vectors."""
    entities: dict[tuple[str, str, str], Data] = {}
    aliases: dict[str, dict[str, str | None]] = defaultdict(dict)
    edges: dict[tuple[str, str, str, str], Data] = {}
    for row in rows:
        mode = row["compile_kwd"]
        payload = json.loads(row["content_with_weight"])
        if not isinstance(payload, dict):
            raise ValueError("Invalid published structure")
        if row["knowledge_graph_kwd"] == "relation":
            link = _struct_graph_relation({**payload, "source": row.get("from_entity_kwd") or payload.get("source"), "target": row.get("to_entity_kwd") or payload.get("target")})
            if link:
                key = mode, link["from"].casefold(), link["type"].casefold(), link["to"].casefold()
                edge = edges.setdefault(key, link)
                description = str(payload.get("description") or "").strip()
                if len(description) > len(edge.get("description", "")):
                    edge["description"] = description
                _merge_source(edge, row)
            continue
        entity = _struct_graph_entity(payload)
        if not entity and not any(payload.get(k) for k in ("name", "text", "term", "title")):
            entity = _struct_graph_entity({**payload, "name": payload.get("id") or payload.get("slug")})
        if not entity:
            continue
        identity = mode, entity["name"].casefold(), entity["type"].casefold()
        current = entities.setdefault(identity, {**entity, "aliases": {}, "mention_count": 0})
        current["mention_count"] += _mention_count({"mention_count": row.get("mention_count_int") or entity["mention_count"]})
        if len(entity["description"]) > len(current["description"]):
            current["description"] = entity["description"]
        for alias in entity["aliases"]:
            current["aliases"].setdefault(alias.casefold(), alias)
        for spelling in (entity["name"], payload.get("id"), payload.get("slug"), *entity["aliases"]):
            _alias(aliases[mode], spelling, current["name"])
        _merge_source(current, row)

    for (mode, name, typ), entity in entities.items():
        entity["aliases"] = list(entity["aliases"].values())
        _finish_source(entity)
        yield mode, "entity", (name, typ), entity
    resolved: dict[tuple[str, str, str, str], Data] = {}
    for (mode, src, typ, dst), link in edges.items():
        start, end = aliases[mode].get(src), aliases[mode].get(dst)
        if not start or not end or start == end:
            continue
        key = mode, start.casefold(), typ, end.casefold()
        edge = resolved.setdefault(key, {"from": start, "to": end, "type": link["type"], "sources": {}})
        if len(link.get("description", "")) > len(edge.get("description", "")):
            edge["description"] = link["description"]
        for doc, ids in link["sources"].items():
            edge["sources"].setdefault(doc, {}).update(ids)
    for (mode, src, typ, dst), edge in resolved.items():
        _finish_source(edge)
        yield mode, "relation", (src, typ, dst), edge


def merge_graph(rows: list[Data]) -> Data:
    """Compatibility projection for published graphs predating individual records."""
    graph: Data = {"entities": [], "relations": []}
    for _, typ, _, payload in _merge_items(rows):
        graph["entities" if typ == "entity" else "relations"].append(payload)
    return graph


def _check_task(task_id: str) -> None:
    if has_canceled(task_id):
        raise TaskCanceledException("Structure build stopped")


def _sources(index: CompilationIndex, key: str, manifests: list[Data], task_id: str) -> Iterator[Data]:
    for batch in batched(manifests, 256, strict=False):
        _check_task(task_id)
        actual = index.read(list(batch))
        for row, manifest in zip(actual, batch, strict=True):
            if (
                row.get("scope_kwd", "doc") != "doc"
                or row.get("kb_id", index.kb_id) != index.kb_id
                or row.get("tenant_id", index.tenant_id) != index.tenant_id
                or row.get("compilation_template_ids") != [key]
                or any(row.get(k) != manifest.get(k) for k in ("id", "doc_id", "compile_kwd", "knowledge_graph_kwd", "compilation_template_kind_kwd"))
            ):
                raise ValueError("Mismatched compiled source")
            yield row


def _aggregate_rows(index: CompilationIndex, kind: str, key: str, items: Iterable[Data]) -> Iterator[tuple[Data, str]]:
    for mode, typ, identity, data in _merge_items(items):
        docs = data.pop("source_doc_ids")
        chunks = data.pop("source_chunk_ids")
        row = {
            "id": stable_row_id("structure_kb", index.tenant_id, index.kb_id, json.dumps([kind, key, mode, typ, *identity])),
            "doc_id": index.kb_id,
            "kb_id": index.kb_id,
            "compile_kwd": mode,
            "scope_kwd": "dataset",
            "knowledge_graph_kwd": typ,
            "compilation_template_ids": [key],
            "compilation_template_kind_kwd": kind,
            "content_with_weight": json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            "source_doc_ids": docs,
            "doc_ids_kwd": docs,
            "source_chunk_ids": chunks,
        }
        if typ == "entity":
            row.update(name_kwd=identity[0], entity_names_kwd=data["aliases"], mention_count_int=data["mention_count"])
            text = data["description"] or data["name"]
        else:
            row.update(from_entity_kwd=data["from"], to_entity_kwd=data["to"])
            text = data.get("description") or f"{data['from']} {data['type']} {data['to']}"
        yield row, text


def _embedding_config(db: Session, kb: Knowledgebase) -> Data:
    # Resolve only the dataset's model, never a document's extraction model.
    if kb.tenant_embd_id:
        return get_model_config_by_id(db, kb.tenant_embd_id, tenant_id=kb.tenant_id, model_type="embedding")
    if kb.embd_id:
        return get_model_config_by_type_and_name(db, kb.tenant_id, "embedding", kb.embd_id)
    return get_tenant_default_model_by_type(db, kb.tenant_id, "embedding")


def _model_id(config: Data) -> str:
    return structures.signature([{key: config.get(key) for key in ("id", "llm_name", "llm_factory", "api_base", "max_tokens")}])


def _stage(index: CompilationIndex, inputs: structures.Sources, task_id: str, model: LLMBundle, model_id: str, previous: dict[str, Data], staged: list[Data]) -> list[Data]:
    result: list[Data] = []
    dimension = 0
    groups: dict[tuple[str, str], list[Data]] = defaultdict(list)
    for stored in previous.values():
        if stored.get("scope_kwd") == "dataset" and stored.get("model_signature") == model_id:
            groups[stored["compilation_template_kind_kwd"], stored["compilation_template_ids"][0]].append(stored)
    for (kind, key), manifests in sorted(inputs.items()):
        _check_task(task_id)
        generation = structures.signature(manifests)
        records = groups.get((kind, key), [])
        reusable = index.reusable(records)
        if records and len(reusable) == len(records) and all(m.get("input_signature") == generation and m.get("publication_size") == len(records) for m in records):
            result.extend(records)
            continue
        start = len(result)
        items = _sources(index, key, manifests, task_id)
        for batch in batched(_aggregate_rows(index, kind, key, items), 32, strict=False):
            _check_task(task_id)
            changed = []
            texts: list[str | None] = []
            for row, text in batch:
                fingerprint = structures.signature([{"model": model_id}, row])
                old = previous.get(row["id"])
                if old and row["id"] in reusable and old.get("fingerprint") == fingerprint:
                    result.append({**old, "input_signature": generation})
                    continue
                row["content_ltks"], row["content_sm_ltks"] = tokenize_for_search(text)
                changed.append((row, fingerprint))
                texts.append(truncate_for_embedding(text, model.max_length))
            if not changed:
                continue
            vectors, _ = model.encode(texts)
            for (row, _), raw in zip(changed, vectors, strict=True):
                vector = [float(value) for value in raw]
                dimension = dimension or len(vector)
                if len(vector) != dimension or not any(vector) or not all(map(math.isfinite, vector)):
                    raise ValueError("Invalid structure embedding")
                row[f"q_{dimension}_vec"] = vector
            _check_task(task_id)
            written = index.write([row for row, _ in changed])
            staged.extend(written)
            for record, (source, fingerprint) in zip(written, changed, strict=True):
                if record.get("id") != source["id"]:
                    raise ValueError("Unexpected structure publication")
                result.append({**record, "input_signature": generation, "input_document_ids": source["doc_ids_kwd"], "fingerprint": fingerprint})
        for record in result[start:]:
            record["model_signature"] = model_id
            record["publication_size"] = len(result) - start
    return result


def _publish(db: Session, index: CompilationIndex, task: Data, inputs: structures.Sources, previous: dict[str, Data], manifests: list[Data], model_id: str) -> None:
    job = task["task_type"]
    # Lock documents before their dataset, as document removal does.
    list(db.scalars(select(Document.id).where(Document.kb_id == index.kb_id, Document.id.in_(task["doc_ids"])).order_by(Document.id).with_for_update()))
    kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == index.kb_id, Knowledgebase.tenant_id == index.tenant_id, Knowledgebase.status == "1").with_for_update())
    current = db.get(Task, task["id"], with_for_update=True, populate_existing=True)
    if (
        not kb
        or not current
        or current.doc_id != GRAPH_RAPTOR_FAKE_DOC_ID
        or current.task_type != job
        or getattr(kb, f"{job}_task_id") != current.id
        or not 0 <= current.progress < 1
        or current.digest != structures.input_digest(inputs)
        or inputs != structures.source_rows(db, kb, job, lock=True)
        or _model_id(_embedding_config(db, kb)) != model_id
        or has_canceled(current.id)
    ):
        raise TaskCanceledException("Compiled documents or task binding changed")
    structures.publish(db, kb, job, previous, manifests)
    now = datetime.now()
    setattr(kb, f"{job}_task_finish_at", now)
    current.progress = 1
    current.process_duration = (now - (current.begin_at or now)).total_seconds()
    current.progress_msg = f"Published {len(manifests)} structure records."
    db.commit()


def build_structure(engine: Engine, task: Data) -> None:
    with Session(engine) as db:
        try:
            kb = db.scalar(select(Knowledgebase).where(Knowledgebase.id == task["kb_id"], Knowledgebase.tenant_id == task["tenant_id"], Knowledgebase.status == "1"))
            job = task["task_type"]
            current = db.get(Task, task["id"], with_for_update=True)
            if not kb or not current or current.task_type != job or getattr(kb, f"{job}_task_id") != current.id or not 0 <= current.progress < 1:
                raise TaskCanceledException("Structure task expired")
            inputs = structures.source_rows(db, kb, job)
            if not inputs or current.digest != structures.input_digest(inputs) or structures.document_ids(inputs) != task["doc_ids"]:
                raise TaskCanceledException("Compiled documents changed")
            index = CompilationIndex(kb.tenant_id, kb.id, kb.name)
            previous = structures.published_for_job(db, kb, job)
            config = _embedding_config(db, kb)
            model_id = _model_id(config)
            model = detached_bundle(db, kb.tenant_id, config)
            current.progress = 0.1
            current.progress_msg = "Reading compiled document structures"
            db.commit()
            staged: list[Data] = []
            try:
                manifests = _stage(index, inputs, task["id"], model, model_id, previous, staged)
                _publish(db, index, task, inputs, previous, manifests, model_id)
            except BaseException:
                db.rollback()
                structures.discard_unpublished(db, index, staged)
                raise
            structures.drain(db, index)
        except BaseException:
            db.rollback()
            kb = db.get(Knowledgebase, task["kb_id"], with_for_update=True, populate_existing=True)
            failed = db.get(Task, task["id"], with_for_update=True, populate_existing=True)
            if kb and kb.tenant_id == task["tenant_id"] and failed and 0 <= failed.progress < 1 and getattr(kb, f"{task['task_type']}_task_id") == failed.id:
                setattr(kb, f"{task['task_type']}_task_finish_at", datetime.now())
                failed.progress = -1
                failed.progress_msg = "Structure build could not publish. Check the compiled sources and retry."
                db.commit()
            raise
