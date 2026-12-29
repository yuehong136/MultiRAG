"""Evidence and plan identities for incremental, dataset-scoped Wiki publication."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from typing import Any

import numpy as np

from ._common import encode, stable_row_id

Row = dict[str, Any]
Writer = tuple[Any, str | None, str | None]


def writer_for(chunk_ids: list[str], sources: dict[str, Writer] | None, default: Writer) -> Writer:
    """Choose a contributing source deterministically, independent of other documents."""
    if sources is None:
        return default
    if not chunk_ids or any(cid not in sources for cid in chunk_ids):
        raise ValueError("Wiki article has no authorized source writer")
    return sources[min(chunk_ids)]


def fingerprint(*values: Any) -> str:
    return stable_row_id(json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def model_identity(model: Any) -> list[str]:
    """Include the resolved model when a template selects a mutable tenant default."""
    config = getattr(model, "model_config", None)
    fields = config if isinstance(config, dict) else {}
    return [str(fields.get(k) or "") for k in ("id", "instance_id", "llm_factory", "llm_name")] + [str(getattr(model, "llm_name", "") or "")]


def _key(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split()) if isinstance(value, str) else ""


def _slug(value: str) -> str:
    key = _key(value)
    return re.sub(r"[\W_]+", "-", key).strip("-") or fingerprint(key)


def merge_facts(rows: list[Row], fields: tuple[str, ...]) -> list[Row]:
    facts: dict[tuple[str, ...], Row] = {}
    for row in rows:
        key = tuple(_key(row.get(k)) for k in fields)
        if not all(key):
            continue
        saved = facts.setdefault(key, {**row, "chunk_ids": []})
        saved["chunk_ids"] = sorted(set(saved["chunk_ids"]).union(row.get("chunk_ids", [])))
    return list(facts.values())


def canonical_names(rows: list[Row], field: str) -> list[Row]:
    """Only collapse explicit aliases in the same category. Keep types independent."""
    grouped: dict[tuple[str, str], int] = {}
    result: dict[int, Row] = {}
    for pos, row in enumerate(rows):
        name = row.get(field)
        if not _key(name):
            continue
        kind = _key(row.get("type"))
        names = [name, *(v for v in row.get("aliases", []) if _key(v))]
        keys = {(kind, _key(v)) for v in names}
        matched = sorted({grouped[key] for key in keys if key in grouped})
        group = matched[0] if matched else pos
        previous = [result.pop(i) for i in matched]
        variants = [*previous, row]
        item = dict(variants[0])
        item.update(
            aliases=sorted({v for r in variants for v in [r[field], *r.get("aliases", [])] if _key(v) and v != item[field]}),
            chunk_ids=sorted({key for r in variants for key in r.get("chunk_ids", [])}),
            mention_count=sum(int(r.get("mention_count", 1)) for r in variants),
        )
        if field == "term":
            item["definition_excerpt"] = max((r.get("definition_excerpt") or "" for r in variants), key=len)
        result[group] = item
        for v in [item[field], *item["aliases"]]:
            grouped[kind, _key(v)] = group
    return list(result.values())


def identities(reduced: Row) -> list[Row]:
    """Give homonyms stable distinct identities before asking a planner to group them."""
    rows: list[Row] = []
    for section, field, kind in (("entities", "name", "entity"), ("concepts", "term", "concept")):
        for item in reduced[section]:
            name = item[field].strip()
            category = item.get("type") or "unknown"
            prefix = "entity/" + _slug(category) if kind == "entity" else "concept"
            rows.append({"record": item, "slug": prefix + "/" + _slug(name), "name": name, "kind": kind, "names": [name, *item.get("aliases", [])]})
    rows.sort(key=lambda row: (_key(row["name"]), row["slug"]))
    seen: set[str] = set()
    for row in rows:
        if row["slug"] in seen:
            row["slug"] += "-" + fingerprint(row["name"], row["record"].get("type"))
        seen.add(row["slug"])
    return rows


class NameVectors:
    """Reuse the exact embedding inputs across deduplication and topic planning."""

    def __init__(self, values: dict[str, list[float]]) -> None:
        self.values = values

    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        return [self.values[name] for name in texts], 0


async def name_vectors(names: list[str], embedding: Any, previous: dict[str, list[float]]) -> NameVectors:
    names = list(dict.fromkeys(names))
    if not names:
        return NameVectors({})
    missing = [name for name in names if name not in previous]
    fresh = await encode(embedding, missing)
    known = {**previous, **dict(zip(missing, fresh, strict=True))}
    vectors = np.asarray([known[name] for name in names], dtype=float)
    if vectors.ndim != 2 or vectors.shape[0] != len(names) or not vectors.shape[1] or not np.isfinite(vectors).all():
        raise ValueError("Invalid Wiki name embeddings")
    return NameVectors(dict(zip(names, vectors.tolist(), strict=True)))


async def topic_communities(records: list[Row], relations: list[Row], embedding: Any) -> list[list[Row]]:
    """Related names widen the 0.72 cosine window. The planner still chooses membership."""
    if len(records) < 2:
        return [records] if records else []
    edges = {frozenset((_key(r["from"]), _key(r["to"]))) for r in relations}
    vectors = np.asarray(await encode(embedding, [r["name"] for r in records]), dtype=float)
    if vectors.ndim != 2 or vectors.shape[0] != len(records) or not vectors.shape[1] or not np.isfinite(vectors).all():
        raise ValueError("Invalid Wiki topic embeddings")
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    vectors = np.divide(vectors, norms, out=np.zeros_like(vectors), where=norms > 0)
    groups: list[list[int]] = []
    for i, row in enumerate(records):
        scores = vectors[:i] @ vectors[i]
        best_score = -1.0
        chosen = None
        for group in groups:
            if len(group) >= 12:
                continue
            for j in group:
                related = frozenset((_key(row["name"]), _key(records[j]["name"]))) in edges
                score = float(scores[j]) + related
                if (related or score >= 0.72) and score > best_score:
                    best_score, chosen = score, group
        if chosen is None:
            groups.append([i])
        else:
            chosen.append(i)
    return [[records[i] for i in group] for group in groups]


def assign_members(candidates: list[Row], suggested: list[Row]) -> list[tuple[Row, list[Row]]]:
    """Bind only submitted identities. Recover omitted items with their own page."""
    available = {r["slug"]: r for r in candidates}
    pages: list[tuple[Row, list[Row]]] = []
    for page in suggested:
        names = page.get("entity_names") or [page["title"]]
        if not isinstance(names, list):
            raise ValueError("Invalid Wiki planner membership")
        keys = {_key(name) for name in names if _key(name)}
        members = [v for v in available.values() if any(_key(name) in keys for name in v["names"])]
        if not members:
            continue
        for member in members:
            del available[member["slug"]]
        pages.append((dict(page), members))
    if suggested and not pages:
        raise ValueError("Wiki planner returned no grounded pages")
    for item in available.values():
        pages.append(({"action": "CREATE", "title": item["name"], "page_type": item["kind"], "slug": item["slug"]}, [item]))
    return pages


def evidence_plan(reduced: Row, groups: list[tuple[Row, list[Row]]], stamps: dict[str, str], mode: str) -> list[Row]:
    """Bind facts to a page only through a live name or an unambiguous alias."""
    lookup: dict[str, list[Row]] = defaultdict(list)
    topics = reduced.get("topic_chunks", {})
    pages = []
    used: set[str] = set()
    for page, members in groups:
        if page["slug"] in used:
            page["slug"] += "-" + fingerprint(sorted(m["slug"] for m in members))
        used.add(page["slug"])
        page["entity_names"] = list(dict.fromkeys(v for item in members for v in item["names"]))
        page["_members"] = [item["record"] for item in members]
        page["_sources"] = sorted({cid for m in members for cid in m["record"]["chunk_ids"]})
        page["_facts"] = []
        page["related_kb_pages"] = []
        for name in dict.fromkeys(_key(n) for n in page["entity_names"]):
            lookup[name].append(page)
        pages.append(page)

    def matches(name: str, fact: Row) -> list[Row]:
        found = lookup.get(_key(name), [])
        if len(found) < 2:
            return found
        return [p for p in found if set(p["_sources"]).intersection(fact["chunk_ids"])]

    for fact in reduced["claims"]:
        for page in matches(fact["subject"], fact):
            page["_facts"].append(fact)
    for edge in reduced["relations"]:
        a, b = matches(edge["from"], edge), matches(edge["to"], edge)
        for source, other in ((a, b), (b, a)):
            for page in source:
                targets = [p["slug"] for p in other if p is not page]
                if targets:
                    page["related_kb_pages"].extend(targets)
                    page["_facts"].append({**edge, "statement": f"{edge['from']} {edge['type']} {edge['to']}", "subject": page["title"]})
    for page in pages:
        page["related_kb_pages"] = sorted(set(page["related_kb_pages"]))
        sources = sorted(set(page["_sources"]).union(*(r["chunk_ids"] for r in page["_facts"])))
        if not sources or not all(stamps.get(cid) for cid in sources):
            raise ValueError("Wiki page has unavailable evidence")
        if not page.get("topic"):
            choices = [(len(set(sources).intersection(ids)), value) for value, ids in topics.items() if _key(value.rsplit("/", 1)[-1]) != _key(page["title"])]
            page["topic"] = max((pair for pair in choices if pair[0]), default=(0, "General"))[1]
        page["topic"] = page["topic"].strip()
        page["_sources"] = sources
        page["_stamp"] = fingerprint(mode, {k: v for k, v in page.items() if k not in {"action", "priority"}}, [stamps[cid] for cid in sources])
    return pages
