"""Read published graph data without exposing internal column names."""

from __future__ import annotations

import heapq
import json
import logging
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import Any

from api.db.db_models import Knowledgebase
from api.db.joint_services.tenant_model_service import build_default_bundle_async, build_named_bundle_async
from common.misc_utils import thread_pool_exec
from core.advanced_rag.knowlege_compile.structure import _struct_graph_entity, _struct_graph_relation, _struct_merge_graph_entities, is_page_index
from core.svr.dataset_structure import merge_graph
from core.utils.compilation_index import CompilationIndex

Data = dict[str, Any]
GRAPH_FULL_THRESHOLD = 1024
WIKI_DEFAULT_LIMIT = 512
GRAPH_TOP_ENTITIES = 256
GRAPH_EXPANSION_CAP = 4096
GRAPH_KEYWORD_CANDIDATES = 16


def read_graph(row: Data) -> Data:
    graph: Data = json.loads(row["content_with_weight"])
    for entity in graph.get("entities", []):
        # Graphs published before the spelling correction remain readable.
        if "discription" in entity:
            legacy = entity.pop("discription")
            entity["description"] = entity.get("description") or legacy or ""
    # Historic graphs may reference a name, id or slug with different
    # casing. The local renderer keys on names. Never resolve collisions
    # by whichever alias happened to appear first.
    aliases: dict[str, str | None] = {}
    for node in graph.get("entities", []):
        name = node.get("name") or node.get("id") or node.get("slug")
        if not name:
            continue
        node["name"] = name
        for spelling in (name, node.get("id"), node.get("slug")):
            if (term := _normal(spelling)) and aliases.setdefault(term, name) != name:
                aliases[term] = None
    for edge in graph.get("relations", []):
        for field in ("from", "to"):
            if canonical := aliases.get(_normal(edge.get(field))):
                edge[field] = canonical
    return graph


def template_id(row: Data) -> str:
    if row["compile_kwd"] == "raptor_graph":
        return "raptor"
    keys = row.get("compilation_template_ids") or []
    if not keys:
        return "legacy:" + row["compile_kwd"]
    if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], str):
        raise ValueError("Ambiguous graph template")
    return keys[0]


def _normal(value: Any) -> str:
    return str(value or "").strip().casefold()


def _validate_scope(index: CompilationIndex, row: Data) -> None:
    if row.get("tenant_id", index.tenant_id) != index.tenant_id or row.get("kb_id", index.kb_id) != index.kb_id:
        raise PermissionError("Mismatched graph scope")


def _read(index: CompilationIndex, manifests: list[Data]) -> list[Data]:
    rows = index.read(manifests)
    for row, manifest in zip(rows, manifests, strict=True):
        _validate_scope(index, row)
        if any(row.get(key) != manifest.get(key) for key in ("id", "doc_id", "compile_kwd", "knowledge_graph_kwd", "compilation_template_ids", "scope_kwd", "compilation_template_kind_kwd")):
            raise PermissionError("Mismatched graph source")
        if manifest.get("scope_kwd") == "dataset" and (row["doc_id"] != index.kb_id or row.get("doc_ids_kwd") != manifest.get("input_document_ids")):
            raise PermissionError("Mismatched dataset graph sources")
    return rows


@dataclass
class Bucket:
    key: str
    kind: str
    label: str
    source: list[Data]
    entities: list[Data]
    relations: list[Data]
    aggregate: bool
    projected: bool = False


def _project(rows: list[Data], aggregate: bool) -> Data:
    if aggregate:
        if not rows or rows[0].get("scope_kwd") != "dataset":
            return merge_graph(rows)
        # These are already merged. Re-folding would count the knowledge
        # base itself as a document and lose the per-document chunk map.
        graph: Data = {"entities": [], "relations": []}
        for row in rows:
            item = json.loads(row["content_with_weight"])
            docs = [src["document_id"] for src in item["sources"]]
            chunks = list(dict.fromkeys(key for src in item["sources"] for key in src["chunk_ids"]))
            if row.get("scope_kwd") != "dataset" or docs != row["doc_ids_kwd"] or chunks != row["source_chunk_ids"]:
                raise PermissionError("Mismatched compiled citations")
            item.update(source_doc_ids=docs, source_chunk_ids=chunks)
            graph["entities" if row["knowledge_graph_kwd"] == "entity" else "relations"].append(item)
        return graph
    entities = []
    edges = []
    for row in rows:
        payload = json.loads(row["content_with_weight"])
        if row["knowledge_graph_kwd"] == "entity":
            if node := _struct_graph_entity(payload, row.get("source_chunk_ids")):
                entities.append(node)
        elif edge := _struct_graph_relation({**payload, "source": row.get("from_entity_kwd") or payload.get("source"), "target": row.get("to_entity_kwd") or payload.get("target")}):
            edges.append(edge)
    return {"entities": _struct_merge_graph_entities(entities), "relations": edges}


def prepare(index: CompilationIndex, manifests: list[Data], sources: dict[str, list[Data]], names: dict[str, str], aggregate: bool, searching: bool) -> list[Bucket]:
    """Use lightweight published keys for large graphs. Read older payloads in bounded batches."""
    groups: dict[str, Data] = {}
    published: dict[str, list[Data]] = defaultdict(list)
    for manifest in manifests:
        if searching and manifest["compile_kwd"] == "raptor_graph":
            continue
        key = template_id(manifest)
        if aggregate and manifest.get("scope_kwd") == "dataset":
            published[key].append(manifest)
            groups.setdefault(key, {})
        else:
            groups[key] = manifest
    for key in sources:
        groups.setdefault(key, {})
    result = []
    for key, graph in groups.items():
        if graph and key in published:
            raise ValueError("Mixed graph generations")
        rows = published.get(key) or sources.get(key, [])
        if graph:
            _validate_scope(index, graph)
        for row in rows:
            _validate_scope(index, row)
            if template_id(row) != key:
                raise PermissionError("Mismatched graph template")
        first = graph or rows[0]
        kind = "raptor" if key == "raptor" else first.get("compilation_template_kind_kwd") or first["compile_kwd"]
        label = names.get(key) or first.get("template_name") or key
        if aggregate and not graph and len(rows) < GRAPH_FULL_THRESHOLD:
            data = _project(_read(index, rows), True)
            result.append(Bucket(key, kind, label, rows, data["entities"], data["relations"], True))
            continue
        if graph and (len(rows) < GRAPH_FULL_THRESHOLD or is_page_index(kind) or kind in ("tree", "raptor")):
            # The ordered tree, RAPTOR, and older graph-only compilations have
            # no interchangeable set of individually indexed entity records.
            item = _read(index, [graph])[0]
            data = read_graph(item)
            label = names.get(key) or item.get("template_name") or key
            result.append(Bucket(key, kind, "RAPTOR Summary" if kind == "raptor" else label, rows, data["entities"], data["relations"], aggregate))
            continue
        entities = []
        relations = []
        pending = []
        for row in rows:
            if row["knowledge_graph_kwd"] == "entity" and row.get("name_kwd"):
                entities.append({"name": row["name_kwd"], "mention_count": row.get("mention_count_int", 1), "aliases": row.get("entity_names_kwd", [])})
            elif row["knowledge_graph_kwd"] == "relation" and row.get("from_entity_kwd") and row.get("to_entity_kwd"):
                relations.append({"from": row["from_entity_kwd"], "to": row["to_entity_kwd"]})
            else:
                pending.append(row)
        hydrated = {}
        for batch in batched(pending, 128):
            for row in _read(index, list(batch)):
                payload = json.loads(row["content_with_weight"])
                if row["knowledge_graph_kwd"] == "entity":
                    if node := _struct_graph_entity(payload):
                        entities.append(node)
                        hydrated[row["id"]] = {**row, "name_kwd": node["name"]}
                elif edge := _struct_graph_relation(payload):
                    relations.append(edge)
                    hydrated[row["id"]] = {**row, "from_entity_kwd": edge["from"], "to_entity_kwd": edge["to"]}
        result.append(Bucket(key, kind, label, [hydrated.get(r["id"], r) for r in rows], entities, relations, aggregate, True))
    return result


def lexical_focus(groups: list[Bucket], keywords: str) -> tuple[str, str] | None:
    """Prefer exact entity names, then aliases and token matches within a name."""
    terms = keywords.split()
    candidates = []
    for group in groups:
        for row in group.entities:
            name = _normal(row.get("name"))
            if not name or name == "-1":
                continue
            aliases = [_normal(alias) for alias in row.get("aliases") or []]
            if name == keywords:
                tier = 0
            elif keywords in aliases:
                tier = 1
            elif all(word in name for word in terms):
                tier = 2
            else:
                continue
            score = (tier, row.get("type") == "title", -int(row.get("mention_count") or 1), len(name))
            candidates.append((score, group.key, name))
    ordered = heapq.nsmallest(GRAPH_KEYWORD_CANDIDATES, candidates, key=lambda item: item[0])
    if ordered and ordered[0][0][0] == 1 and len({(key, name) for score, key, name in candidates if score[0] == 1}) > 1:
        return None
    return ordered[0][1:] if ordered else None


async def semantic_focus(groups: list[Bucket], keywords: str, index: CompilationIndex, kb: Knowledgebase) -> tuple[str, str] | None:
    entities = [row for group in groups for row in group.source if row.get("knowledge_graph_kwd") == "entity"]
    if not any(r.get("vector_field") or any(re.fullmatch(r"q_\d+_vec", field) for field in r) for r in entities):
        return None
    try:
        ref = kb.tenant_embd_id or kb.embd_id
        model = await build_named_bundle_async(kb.tenant_id, "embedding", ref) if ref else await build_default_bundle_async(kb.tenant_id, "embedding")
        encoded, _ = await thread_pool_exec(model.encode_queries, keywords)
        vec = [float(v) for v in encoded]
    except Exception:
        logging.warning("Graph query embedding unavailable")
        return None
    if not any(vec) or not all(map(math.isfinite, vec)):
        return None
    field = f"q_{len(vec)}_vec"
    eligible = [row for row in entities if row.get("vector_field") == field or row.get(field)]
    if not eligible:
        return None
    hits = await thread_pool_exec(index.rank, eligible, vec, 1, 0.0)
    if not hits:
        return None
    (hit,) = hits
    manifest = next((m for m in eligible if m["id"] == hit["id"]), None)
    if manifest is None:
        raise PermissionError("Graph candidate outside authorized publication")
    (row,) = await thread_pool_exec(_read, index, [manifest])
    entity = _struct_graph_entity(json.loads(row["content_with_weight"]))
    return (template_id(row), _normal(entity["name"])) if entity else None


def _endpoints(edge: Data) -> tuple[str, str]:
    return _normal(edge.get("from")), _normal(edge.get("to"))


def _select(group: Bucket, focus: str) -> tuple[set[str], set[tuple[str, str]]] | None:
    if not focus and (group.kind == "raptor" or len(group.entities) + len(group.relations) < GRAPH_FULL_THRESHOLD):
        return None
    available = {_normal(r.get("name")) for r in group.entities}
    if focus:
        if focus not in available:
            return set(), set()
        selected = {focus}
    else:
        counts: Counter[str] = Counter()
        for row in group.entities:
            counts[_normal(row.get("name"))] += int(row.get("mention_count") or 1)
        selected = {name for name, _ in counts.most_common(GRAPH_TOP_ENTITIES)}
    seeds = selected.copy()
    paths: set[tuple[str, str]] = set()
    parents: dict[str, list[str]] = defaultdict(list)
    for edge in group.relations:
        src, dst = _endpoints(edge)
        if src not in available or dst not in available or src == dst:
            continue
        if focus and (group.kind == "tree" or is_page_index(group.kind)):
            parents[dst].append(src)
        elif src in seeds or (focus and dst in seeds):
            paths.add((src, dst))
            selected.update([src, dst])
            if len(paths) >= GRAPH_EXPANSION_CAP:
                break
    pending = [focus] if parents else []
    while pending and len(paths) < GRAPH_EXPANSION_CAP:
        child = pending.pop()
        for parent in parents[child]:
            if parent not in selected:
                paths.add((parent, child))
                selected.add(parent)
                pending.append(parent)
                if len(paths) >= GRAPH_EXPANSION_CAP:
                    break
    return selected, paths


def _render(index: CompilationIndex, group: Bucket, focus: str) -> Data | None:
    choice = _select(group, focus)
    entities, edges = group.entities, group.relations
    if group.projected:
        selected = []
        for row in group.source:
            if (
                choice is None
                or (row["knowledge_graph_kwd"] == "entity" and _normal(row.get("name_kwd")) in choice[0])
                or (_normal(row.get("from_entity_kwd")), _normal(row.get("to_entity_kwd"))) in choice[1]
            ):
                selected.append(row)
        graph = _project(_read(index, selected), group.aggregate)
        entities, edges = graph["entities"], graph["relations"]
    if choice is not None:
        entities = [r for r in entities if _normal(r.get("name")) in choice[0]]
        edges = [edge for edge in edges if _endpoints(edge) in choice[1]][:GRAPH_EXPANSION_CAP]
    if group.kind != "raptor":
        available = {_normal(node.get("name")) for node in entities}
        edges = [edge for edge in edges if (ends := _endpoints(edge))[0] != ends[1] and all(name in available for name in ends)]
    if group.aggregate and group.kind == "mind_map":
        connected = {name for edge in edges for name in _endpoints(edge)}
        entities = [r for r in entities if _normal(r.get("name")) in connected]
    if (focus or group.kind == "mind_map") and not entities:
        return None
    return {"template_id": group.key, "template_name": group.label, "kind": group.kind, "entities": entities, "relations": edges}


async def display(index: CompilationIndex, kb: Knowledgebase, manifests: list[Data], sources: dict[str, list[Data]], names: dict[str, str], keywords: str, *, aggregate: bool) -> list[Data]:
    query = _normal(keywords)
    groups = await thread_pool_exec(prepare, index, manifests, sources, names, aggregate, bool(query))
    if query:
        focus = await thread_pool_exec(lexical_focus, groups, query) or await semantic_focus(groups, query, index, kb)
        if not focus:
            return []
        groups = [g for g in groups if g.key == focus[0]]
    else:
        focus = None
    return [result for group in groups if (result := await thread_pool_exec(_render, index, group, focus[1] if focus else ""))]


def _wiki_rank(pages: list[Data], query: str) -> list[Data]:
    # The publication includes current titles, aliases and summaries. Rank
    # only these pages (not draft bodies or a different dataset's index).
    terms = list(dict.fromkeys(re.findall(r"\w+", query))) or [query]
    documents = []
    frequencies: Counter[str] = Counter()
    for page in pages:
        title = _normal(page["title_kwd"])
        aliases = [_normal(v) for v in page.get("entity_names_kwd", [])]
        text = " ".join([title, _normal(page["slug_kwd"]), *aliases, _normal(page.get("summary_with_weight"))])
        counts = {t: occurrences for t in terms if (occurrences := text.count(t))}
        frequencies.update(counts.keys())
        documents.append((page, title, aliases, counts, len(text)))
    average = sum(doc[-1] for doc in documents) / max(len(documents), 1) or 1
    scores = []
    for page, title, aliases, counts, size in documents:
        if not counts:
            continue
        norm = 1.2 * (0.25 + 0.75 * size / average)
        score = sum(math.log1p((len(documents) - frequencies[t] + 0.5) / (frequencies[t] + 0.5)) * n * 2.2 / (n + norm) for t, n in counts.items())
        scores.append(((query == title, query in aliases, score), page))
    return [page for _, page in sorted(scores, key=lambda item: item[0], reverse=True)]


def wiki_graph(index: CompilationIndex, manifests: list[Data], node: str, keywords: str, limit: int | None) -> Data:
    cap = WIKI_DEFAULT_LIMIT if limit is None else max(1, min(limit, 1024))
    slug = node.strip()
    query = "" if slug else _normal(keywords)
    lookup = {r["slug_kwd"]: r for r in manifests}
    pages = []
    if slug:
        seeds = [lookup[slug]] if slug in lookup else []
    elif query:
        for batch in batched(manifests, 64):
            for row in _read(index, list(batch)):
                pages.append({k: row[k] for k in ("id", "slug_kwd", "title_kwd", "entity_names_kwd", "summary_with_weight") if k in row})
        seeds = [lookup[p["slug_kwd"]] for p in _wiki_rank(pages, query)[:cap]]
    else:
        seeds = manifests[:cap]
    selected: dict[str, Data] = {}
    for seed in _read(index, seeds) if seeds else []:
        if len(selected) >= cap:
            break
        key = seed["slug_kwd"]
        if key not in lookup:
            raise PermissionError("Wiki slug changed")
        targets = [target for target in seed.get("outlinks_kwd", []) if target in lookup and target != key]
        if not targets and (query or slug):
            continue
        selected[key] = lookup[key]
        for target in targets:
            if len(selected) >= cap:
                break
            selected[target] = lookup[target]
    rows = _read(index, list(selected.values())) if selected else []
    pairs = [(r["slug_kwd"], target) for r in rows for target in dict.fromkeys(r.get("outlinks_kwd", [])) if target in selected and target != r["slug_kwd"]]
    linked = {key for pair in pairs for key in pair}
    # Bare slugs may be shared by e.g. an entity and a concept. Relations
    # preserve both page types to identify their endpoints without guessing.
    edges = [{"from_type": left.partition("/")[0], "from": left.partition("/")[2], "to_type": right.partition("/")[0], "to": right.partition("/")[2]} for left, right in pairs]
    entities = [
        {
            "slug": r["slug_kwd"].partition("/")[2],
            "name": r["title_kwd"],
            "aliases": r.get("entity_names_kwd", []),
            "description": r.get("summary_with_weight", ""),
            "type": r["page_type_kwd"],
            "weight": r.get("outlinks_int", 0),
            "source_chunk_ids": r.get("source_chunk_ids", []),
        }
        for r in rows
        if r["slug_kwd"] in linked
    ]
    return {"entities": entities, "relations": edges}
