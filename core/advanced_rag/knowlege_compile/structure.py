#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import asyncio
import datetime
import heapq
import json
import logging
import re
from collections.abc import Awaitable, Callable
from itertools import count
from typing import Any, TypeVar

import xxhash

from common.exceptions import TaskCanceledException
from common.misc_utils import thread_pool_exec
from common.token_utils import num_tokens_from_string
from core.graphrag.utils import chat_limiter
from core.prompts.generator import gen_json

from ._common import bounded_map, knowledge_compile_gen_conf
from ._common import (
    build_chunk_batches as _build_chunk_batches,
)
from ._common import (
    encode as _encode,
)
from ._common import (
    find_vec_field as _find_vec_field,
)
from ._common import (
    run_chunked_pipeline as _run_chunked_pipeline,
)
from ._common import (
    stable_row_id as _stable_row_id,
)
from ._common import (
    tokenize_for_search as _tokenize_for_search,
)
from ._common import (
    union_ordered as _union_ordered,
)

_LOCAL_DEDUP_GROUP_CONCURRENCY = 8
_ES_DEDUP_KNN_CONCURRENCY = 8
_ES_DEDUP_LLM_CONCURRENCY = 16
_ES_DEDUP_LLM_BATCH_SIZE = 16
_ES_DEDUP_EMBED_BATCH_SIZE = 64
_ES_DEDUP_INSERT_BATCH_SIZE = 256

Row = dict[str, Any]
_T = TypeVar("_T")


class LLMCallPool:
    """One queue per compilation. Lower priorities run first, FIFO within a priority."""

    def __init__(self, max_concurrency: int, max_pending: int | None = None) -> None:
        self.max_concurrency = max(1, max_concurrency)
        # Structure jobs use the priority queue without an admission cap.
        self.max_pending = max(self.max_concurrency, max_pending) if max_pending is not None else None
        self._waiting: list[tuple[int, int]] = []
        self._tickets = count()
        self._active = 0
        self._condition = asyncio.Condition()

    @property
    def active_count(self) -> int:
        return self._active

    @property
    def pending_count(self) -> int:
        return self._active + len(self._waiting)

    def wrap(self, chat: Any, *, priority: int) -> "PooledChatModel":
        return PooledChatModel(self, chat, priority)

    async def call(self, priority: int, invoke: Callable[[], Awaitable[str]]) -> str:
        async with self._condition:
            if self.max_pending is not None:
                await self._condition.wait_for(lambda: self.max_pending is None or self.pending_count < self.max_pending)
            ticket = (priority, next(self._tickets))
            heapq.heappush(self._waiting, ticket)
            try:
                await self._condition.wait_for(lambda: self._active < self.max_concurrency and self._waiting[0] == ticket)
            except BaseException:
                self._waiting.remove(ticket)
                heapq.heapify(self._waiting)
                self._condition.notify_all()
                raise
            heapq.heappop(self._waiting)
            self._active += 1
            self._condition.notify_all()
        try:
            return await invoke()
        finally:
            async with self._condition:
                self._active -= 1
                self._condition.notify_all()


class PooledChatModel:
    def __init__(self, pool: LLMCallPool, chat: Any, priority: int) -> None:
        self.pool = pool
        self.chat_model = chat
        self.priority = priority

    def __getattr__(self, name: str) -> Any:
        return getattr(self.chat_model, name)

    async def async_chat(self, system: str, history: list[Row], gen_conf: Row | None = None, **kwargs: Any) -> str:
        gen_conf = knowledge_compile_gen_conf(self.chat_model, gen_conf)

        async def invoke() -> str:
            async with chat_limiter:
                return await self.chat_model.async_chat(system, history, gen_conf=gen_conf, **kwargs)

        return await self.pool.call(self.priority, invoke)


async def _request_json(system: str, prompt: str, chat: Any, *, gen_conf: Row) -> Any:
    if isinstance(chat, PooledChatModel):
        # Admission belongs to the actual call, after its priority ticket is ready.
        return await gen_json(system, prompt, chat, gen_conf=gen_conf)
    async with chat_limiter:
        return await gen_json(system, prompt, chat, gen_conf=gen_conf)


async def _finish_native(work: Awaitable[_T]) -> _T:
    """Worker threads can still stage native rows after a canceled await. Drain before cleanup."""
    task = asyncio.ensure_future(work)
    canceled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            canceled = True
    result = task.result()
    if canceled:
        raise asyncio.CancelledError
    return result


async def _struct_embed(embd_mdl: Any, texts: list[str]) -> list:
    vectors = await _finish_native(_encode(embd_mdl, texts))
    if len(vectors) != len(texts) or any(not len(vector) for vector in vectors):
        raise ValueError("Incomplete structure embedding response")
    return vectors


_STRUCT_TYPES = ("list", "set", "hypergraph")


def _struct_normalize_kind(kind: Any) -> str:
    if not isinstance(kind, str):
        return ""
    return kind.strip().lower().replace("-", "_")


def _storage_type(value: Any) -> str:
    kind = _struct_normalize_kind(value)
    return "hypergraph" if kind in {"graph", "knowledge_graph"} else kind


def is_page_index(value: Any) -> bool:
    return _struct_normalize_kind(value) in {"page_index", "pageindex"}


def order_page_index(graph: dict[str, Any], chunk_ids: list[str]) -> None:
    """Order by the first known source. Stable ties retain extraction order."""
    positions = {key: index for index, key in enumerate(dict.fromkeys(chunk_ids)) if key}

    def position(entity: dict[str, Any]) -> int:
        ids = entity.get("source_chunk_ids") or []
        return min((positions[cid] for cid in ids if isinstance(cid, str) and cid in positions), default=len(chunk_ids))

    graph["entities"] = sorted(graph.get("entities") or [], key=position)


def _struct_localize(value: Any, language: str = "en") -> str:
    """Render multilingual values to a single string (mirrors loader._localize_data)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(f"{i + 1}. {item}" for i, item in enumerate(value))
    if isinstance(value, dict):
        v = value.get(language)
        if v is None and language != "en":
            v = value.get("en")
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return "\n".join(f"{i + 1}. {item}" for i, item in enumerate(v))
    return ""


def _struct_get(cfg: dict, *keys: Any, default: Any = None) -> Any:
    """Case-insensitive lookup against the first matching key."""
    if not isinstance(cfg, dict):
        return default
    for k in keys:
        if k in cfg:
            return cfg[k]
        kl = k.lower()
        for ck in cfg.keys():
            if isinstance(ck, str) and ck.lower() == kl:
                return cfg[ck]
    return default


def _struct_infer_type(parser_config: dict) -> str:
    explicit = _struct_get(parser_config, "compile_type")
    normalized_explicit = _storage_type(explicit)
    if normalized_explicit in _STRUCT_TYPES:
        return normalized_explicit
    kind = _struct_get(parser_config, "kind")
    normalized_kind = _storage_type(kind)
    if normalized_kind:
        return normalized_kind
    output = _struct_get(parser_config, "output", default={}) or {}
    if _struct_get(output, "entities") and _struct_get(output, "relations"):
        return "hypergraph"
    return "list"


def _struct_supported_type(parser_config: dict, autotype: str) -> bool:
    if autotype in _STRUCT_TYPES:
        return True
    kind = _struct_get(parser_config, "kind")
    return _storage_type(kind) == autotype


def _struct_render_fields(fields: list, language: str) -> tuple[str, str]:
    """Return (bulleted field descriptions, JSON skeleton for one item)."""
    lines = []
    skeleton_parts = []
    for f in fields or []:
        name = f.get("name", "")
        ftype = f.get("type", "str")
        desc = _struct_localize(f.get("description", ""), language)
        required = f.get("required")
        req_label = "optional" if required is False else "required"
        lines.append(f"- {name} ({ftype}, {req_label}): {desc}")
        if ftype == "list":
            placeholder = "[<string>, ...]"
        elif ftype == "int":
            placeholder = "<int>"
        elif ftype == "float":
            placeholder = "<float>"
        elif ftype == "bool":
            placeholder = "<true|false>"
        else:
            placeholder = "<string>"
        skeleton_parts.append(f'"{name}": {placeholder}')
    return "\n".join(lines), "{ " + ", ".join(skeleton_parts) + " }"


def _struct_render_type_fields(fields: list, language: str, *, kind: str) -> tuple[str, str]:
    """Render the new compilation-template field shape.

    New templates define allowed item ``type`` values with descriptions/rules,
    rather than arbitrary output field names. The extraction output keeps a
    stable shape so downstream merge logic can compare concrete items instead
    of collapsing every item into the template type.
    """
    lines: list[str] = []
    type_values: list[str] = []
    for f in fields or []:
        if not isinstance(f, dict):
            continue
        typ = f.get("type")
        typ = typ.strip() if isinstance(typ, str) else ""
        if not typ:
            continue
        type_values.append(typ)
        lines.append(f"- type: {typ}")
        desc = _struct_localize(f.get("description"), language)
        rule = _struct_localize(f.get("rule"), language)
        if desc:
            lines.append(f"  description: {desc}")
        if rule:
            lines.append(f"  rule: {rule}")

    if not type_values:
        type_values.append("other")
        lines.append("- type: other")

    if kind == "relation":
        skeleton = (
            '{ "type": "<one of: '
            + "|".join(type_values)
            + '>", "source": "<known entity name>", "target": "<known entity name>", "description": "<evidence or relation description>", "source_chunk_ids": ["<source chunk id>", ...] }'
        )
    else:
        skeleton = (
            '{ "type": "<one of: '
            + "|".join(type_values)
            + '>", "name": "<exact extracted item text>", "description": "<evidence, definition, or detail from the source>", "source_chunk_ids": ["<source chunk id>", ...] }'
        )
    return "\n".join(lines), skeleton


def _struct_hypergraph_prompts(parser_config: Row, language: str = "en", *, rechunk: bool = False) -> tuple[str, str]:
    autotype = _struct_infer_type(parser_config)
    guideline = _struct_get(parser_config, "guideline", default={}) or {}
    output = _struct_get(parser_config, "output", default={}) or {}
    options = _struct_get(parser_config, "options", default={}) or {}
    uses_template_shape = bool(_struct_get(parser_config, "entity") or _struct_get(parser_config, "relation"))

    target = _struct_localize(_struct_get(guideline, "target"), language)
    rules_e = _struct_localize(_struct_get(guideline, "rules_for_entities"), language)
    rules_r = _struct_localize(_struct_get(guideline, "rules_for_relations"), language)
    rules_t = _struct_localize(_struct_get(guideline, "rules_for_time"), language)
    global_rules = _struct_localize(_struct_get(parser_config, "global_rules"), language)

    observation_time = _struct_get(options, "observation_time") or datetime.date.today().isoformat()
    if rules_t and "{observation_time}" in rules_t:
        rules_t = rules_t.replace("{observation_time}", observation_time)

    entities_cfg = _struct_get(parser_config, "entity", default={}) or {} if uses_template_shape else _struct_get(output, "entities", default={}) or {}
    relations_cfg = _struct_get(parser_config, "relation", default={}) or {} if uses_template_shape else _struct_get(output, "relations", default={}) or {}
    ent_desc = _struct_localize(_struct_get(entities_cfg, "description"), language)
    rel_desc = _struct_localize(_struct_get(relations_cfg, "description"), language)
    ent_fields = _struct_get(entities_cfg, "fields", default=[]) or []
    rel_fields = _struct_get(relations_cfg, "fields", default=[]) or []
    if uses_template_shape:
        ent_fields_text, ent_skel = _struct_render_type_fields(ent_fields, language, kind="entity")
        rel_fields_text, rel_skel = _struct_render_type_fields(rel_fields, language, kind="relation")
    else:
        ent_fields_text, ent_skel = _struct_render_fields(ent_fields, language)
        rel_fields_text, rel_skel = _struct_render_fields(rel_fields, language)

    node_parts = [f"# Role and Task:\n{target}"] if target else []
    if global_rules:
        node_parts.append(f"## Global Rules:\n{global_rules}")
    if rules_e:
        node_parts.append(f"## Entity Extraction Rules:\n{rules_e}")
    if ent_desc:
        node_parts.append(f"## Entity Description:\n{ent_desc}")
    node_parts.append(f"## Entity Fields:\n{ent_fields_text}")
    if rechunk:
        rules = _struct_localize(parser_config.get("rechunk_rules"), language)
        node_parts.append(
            "## Semantic grouping:\n"
            "Group adjacent input passages in source order. Use each passage exactly once. "
            "Use t1-t3 to abbreviate consecutive IDs. Keep tables, figures and code blocks intact. "
            "Only return grouping metadata. Never return or rewrite the source text.\n"
            f"{rules}\n\n"
            "## Response Format:\n"
            'Return a single JSON object {"chunks":[{"id":"c1","source_chunk_ids":["t1-t3"]}],'
            f'"items":[{ent_skel}]}}. Each item must use source_chunk_ids containing only the supporting group IDs, e.g. ["c1"]. '
            "Return JSON only, no commentary."
        )
    else:
        node_parts.append(
            "## Response Format:\n"
            "Reply with a single JSON object of the form: "
            f'{{"items": [{ent_skel}, ...]}}.\n'
            f'Auto-type: "{_struct_infer_type(parser_config)}". ' + ("Items must be unique. " if autotype == "set" else "") + "Return JSON only, no commentary."
        )
    node_prompt = "\n\n".join(node_parts)

    if not relations_cfg:
        return node_prompt, ""

    edge_parts = [f"# Role and Task:\n{target}"] if target else []
    if global_rules:
        edge_parts.append(f"## Global Rules:\n{global_rules}")
    if rules_r:
        edge_parts.append(f"## Relation Extraction Rules:\n{rules_r}")
    if rules_t:
        edge_parts.append(f"## Time Rules:\n{rules_t}")
    if rel_desc:
        edge_parts.append(f"## Relation Description:\n{rel_desc}")
    edge_parts.append(f"## Relation Fields:\n{rel_fields_text}")
    edge_parts.append("## Known Entities:\n{known_nodes}")
    edge_parts.append(
        "## Response Format:\n"
        "Reply with a single JSON object of the form: "
        f'{{"items": [{rel_skel}, ...]}}.\n'
        "Only create relations between entities listed in 'Known Entities'. "
        "Return JSON only, no commentary."
    )
    edge_prompt = "\n\n".join(edge_parts)

    return node_prompt, edge_prompt


def _struct_entity_id_field(parser_config: dict) -> str:
    if _struct_get(parser_config, "entity"):
        return "name"
    identifiers = _struct_get(parser_config, "identifiers", default={}) or {}
    entity_id = _struct_get(identifiers, "entity_id")
    if isinstance(entity_id, str) and "{" not in entity_id and entity_id.strip():
        return entity_id.strip()
    entities_cfg = _struct_get(_struct_get(parser_config, "output", default={}) or {}, "entities", default={}) or {}
    for f in _struct_get(entities_cfg, "fields", default=[]) or []:
        if f.get("required") is not False:
            return f.get("name", "name")
    return "name"


def _struct_unwrap_items(res: Any) -> list:
    if res is None:
        return []
    if isinstance(res, dict):
        items = res.get("items")
        if isinstance(items, list):
            return [it for it in items if isinstance(it, dict)]
        return []
    if isinstance(res, list):
        return [it for it in res if isinstance(it, dict)]
    return []


_STRUCT_USER_PROMPT = (
    "## Source Text:\n"
    "Each source chunk is enclosed by [CHUNK_ID: ...] and [END_CHUNK]. "
    "For every entity and relation, return source_chunk_ids containing only "
    "the IDs of chunks that support that item.\n"
    "{text}\n\n## Output (JSON only):"
)


def _struct_source_segment(chunk_id: str, text: str) -> str:
    return f"[CHUNK_ID: {chunk_id}]\n{text}\n[END_CHUNK]"


def _struct_payload_chunk_ids(payload: Row, batch_ids: list[str]) -> list[str]:
    """Ignore references outside this prompt, including other template batches."""
    raw = payload.get("source_chunk_ids")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return list(batch_ids)
    allowed = set(batch_ids)
    return list(dict.fromkeys(cid for value in raw if isinstance(value, (str, int)) and (cid := str(value).strip()) in allowed)) or list(batch_ids)


def _struct_expand_source_chunk_ids(raw: Any, source_texts: dict[str, str]) -> list[str]:
    """Bound work and allocation to the actual batch, even for malformed ranges."""
    values = [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list):
        return []
    selected: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value in source_texts:
            selected.add(value)
        elif match := re.fullmatch(r"t(\d{1,10})\s*-\s*t(\d{1,10})", value, flags=re.IGNORECASE):
            first, last = sorted(map(int, match.groups()))
            selected.update(k for k in source_texts if k.startswith("t") and k[1:].isdecimal() and first <= int(k[1:]) <= last)
    return [key for key in source_texts if key in selected]


def _group_sources(raw: Any, candidates: list[Row], doc_id: str) -> tuple[list[Row], dict[str, list[str]]]:
    # Only the actual in-memory input may supply content or addresses. Headings
    # that look like prompt delimiters in a source cannot inject new rows.
    texts = {row["id"]: row["text"] for row in candidates}
    table_keys = {row["id"]: row["table_key"] for row in candidates if row.get("table_key") is not None}
    owners: dict[str, int] = {}
    labels: dict[int, str] = {}
    for index, group in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(group, dict):
            continue
        label = group.get("id")
        if isinstance(label, str) and label.strip():
            labels[index] = label.strip()
        for cid in _struct_expand_source_chunk_ids(group.get("source_chunk_ids"), texts):
            owners.setdefault(cid, index)
    # Emit in source order. Split non-contiguous or atomic ranges rather than
    # moving, omitting or duplicating any passage. A repeated label can only
    # refer to its first group.
    spans: list[list[str]] = []
    previous: Row = {}
    for row in candidates:
        cid = row["id"]
        if previous and cid in owners and owners[cid] == owners.get(previous["id"]) and not (row.get("atomic") or previous.get("atomic")) and row["ordinal"] == previous["ordinal"] + 1:
            spans[-1].append(cid)
        else:
            spans.append([cid])
        previous = row
    groups: list[Row] = []
    aliases: dict[str, list[str]] = {}
    seen: dict[str, int] = {}
    for ids in spans:
        text = "\n\n".join(texts[cid] for cid in ids)
        # The pipeline preserves a separate metadata identity for equal rows
        # on different sheets. Freeze it before emitting graph citations.
        key = _stable_row_id("semantic", doc_id, *ids, text)
        if ids[0] in table_keys:
            key = xxhash.xxh64(f"\0table:{table_keys[ids[0]]}\0{text}{doc_id}".encode()).hexdigest()
        groups.append({"id": key, "source_chunk_ids": ids, "text": text})
        owner = owners.get(ids[0])
        if owner is not None and (label := labels.get(owner)) and seen.setdefault(label, owner) == owner:
            aliases.setdefault(label, []).append(key)
    return groups, aliases


def _formal_addresses(items: list[Row], aliases: dict[str, list[str]]) -> None:
    for item in items:
        ids = item.get("source_chunk_ids")
        if isinstance(ids, str):
            ids = [ids]
        item["source_chunk_ids"] = list(dict.fromkeys(key for value in (ids if isinstance(ids, list) else []) if isinstance(value, str) for key in aliases.get(value.strip(), [])))


async def _extract_graph(
    text: str, parser_config: Row, chat_mdl: Any, language: str, *, candidates: list[Row] | None = None, doc_id: str = "", check: Callable[[], None] | None = None
) -> tuple[list[Row], list[Row], list[Row]]:
    node_prompt, edge_prompt_template = _struct_hypergraph_prompts(parser_config, language, rechunk=candidates is not None)
    user_prompt = _STRUCT_USER_PROMPT.format(text=text)
    if candidates is not None:
        user_prompt = f"## Source passages:\n{text}\n\nGroup passages and extract items using the new group IDs. Return JSON only."
    node_res = await _request_json(node_prompt, user_prompt, chat_mdl, gen_conf=knowledge_compile_gen_conf(chat_mdl, {"temperature": 0.1}))
    nodes = _struct_unwrap_items(node_res)
    groups: list[Row] = []
    if check:
        check()
    if candidates is not None:
        if not isinstance(node_res, dict) or not isinstance(node_res.get("items"), list):
            raise ValueError("Invalid semantic grouping response")
        groups, aliases = _group_sources(node_res.get("chunks"), candidates, doc_id)
        _formal_addresses(nodes, aliases)
        user_prompt = _STRUCT_USER_PROMPT.format(text="\n\n".join(_struct_source_segment(row["id"], row["text"]) for row in groups))

    id_field = _struct_entity_id_field(parser_config)
    known_keys = []
    for n in nodes:
        v = n.get(id_field)
        if v is None:
            continue
        v_str = str(v).strip()
        if v_str and v_str not in known_keys:
            known_keys.append(v_str)
    known_str = "- " + "\n- ".join(known_keys) if known_keys else "(none)"

    if not edge_prompt_template:
        return nodes, [], groups

    edge_prompt = edge_prompt_template.replace("{known_nodes}", known_str)
    edge_res = await _request_json(edge_prompt, user_prompt, chat_mdl, gen_conf=knowledge_compile_gen_conf(chat_mdl, {"temperature": 0.1}))
    edges = _struct_unwrap_items(edge_res)

    if candidates is not None:
        if not isinstance(edge_res, dict) or not isinstance(edge_res.get("items"), list):
            raise ValueError("Invalid semantic relation response")
        _formal_addresses(edges, {row["id"]: [row["id"]] for row in groups})
    return nodes, edges, groups


async def _struct_extract_hypergraph(text: str, parser_config: Row, chat_mdl: Any, language: str) -> tuple[list[Row], list[Row]]:
    nodes, edges, _ = await _extract_graph(text, parser_config, chat_mdl, language)
    return nodes, edges


async def extract_semantic_batch(candidates: list[Row], doc_id: str, config: Row, chat: Any, language: str, check: Callable[[], None]) -> tuple[list[Row], Row]:
    check()
    source = "\n\n".join(_struct_source_segment(row["id"], row["text"]) for row in candidates)
    nodes, edges, groups = await _extract_graph(source, config, chat, language, candidates=candidates, doc_id=doc_id, check=check)
    check()
    return groups, {
        "sources": {g["id"]: _stable_row_id(g["text"]) for g in groups},
        "nodes": nodes,
        "edges": edges,
    }


def _struct_payload_description(payload: dict) -> str:
    """Embed item content, never its source addresses."""
    parts: list[str] = []
    for k, v in payload.items():
        if k == "source_chunk_ids":
            continue
        if isinstance(v, (list, tuple)):
            for item in v:
                if item is None:
                    continue
                s = str(item).strip()
                if s:
                    parts.append(s)
        else:
            s = str(v).strip()
            if s:
                parts.append(s)
    return " ".join(parts)


def _struct_load_payload(doc: dict) -> dict:
    try:
        payload = json.loads(doc.get("content_with_weight") or "{}")
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _mention_count(payload: dict[str, Any]) -> int:
    try:
        return max(1, int(payload.get("mention_count") or 1))
    except (TypeError, ValueError, OverflowError):
        return 1


def _struct_graph_entity(payload: dict, source_chunk_ids: list | None = None) -> dict | None:
    name = payload.get("name") or payload.get("text") or payload.get("term") or payload.get("title")
    name = str(name).strip() if name is not None else ""
    if not name or name == "-1":
        return None
    typ = payload.get("type") or "other"
    typ = str(typ).strip() if typ is not None else "other"
    aliases = payload.get("aliases")
    if isinstance(aliases, str):
        aliases = [aliases]
    if not isinstance(aliases, list):
        aliases = []
    aliases = [str(a).strip() for a in aliases if str(a).strip()]
    description = payload.get("description") or payload.get("discription") or payload.get("definition_excerpt") or ""
    if isinstance(source_chunk_ids, str):
        source_chunk_ids = [source_chunk_ids]
    source_chunk_ids = _struct_union_chunk_ids(source_chunk_ids)
    return {
        "aliases": aliases,
        "mention_count": _mention_count(payload),
        "name": name,
        "source_chunk_ids": source_chunk_ids,
        "type": typ or "other",
        "description": str(description).strip() if description is not None else "",
    }


def _struct_graph_relation(payload: dict) -> dict | None:
    src = payload.get("source") or payload.get("src") or payload.get("from")
    tgt = payload.get("target") or payload.get("tgt") or payload.get("to")
    src = str(src).strip() if src is not None else ""
    tgt = str(tgt).strip() if tgt is not None else ""
    if not src or not tgt or "-1" in (src, tgt):
        return None
    typ = payload.get("type") or "related"
    return {
        "from": src,
        "to": tgt,
        "type": str(typ).strip() if typ is not None else "related",
    }


def _struct_merge_graph_entities(entities: list[dict]) -> list[dict]:
    merged: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for entity in entities:
        key = (entity["name"], entity.get("type") or "other")
        if key not in merged:
            merged[key] = entity
            order.append(key)
            continue
        target = merged[key]
        target["mention_count"] = int(target.get("mention_count") or 0) + int(entity.get("mention_count") or 1)
        aliases = target.setdefault("aliases", [])
        for alias in entity.get("aliases") or []:
            if alias not in aliases:
                aliases.append(alias)
        if not target.get("description") and entity.get("description"):
            target["description"] = entity["description"]
        target["source_chunk_ids"] = _struct_union_chunk_ids(
            target.get("source_chunk_ids"),
            entity.get("source_chunk_ids"),
        )
    return [merged[key] for key in order]


def _struct_relation_member_fields(parser_config: dict) -> tuple:
    """Return (source_field, target_field) for relation docs, or (None, None).

    Looks at ``identifiers.relation_members`` first (dict form for graph-style
    configs, e.g. ``{source: source, target: target}``); falls back to the
    conventional ``source`` / ``target`` field names if both appear in the
    relation schema.
    """
    identifiers = _struct_get(parser_config, "identifiers", default={}) or {}
    members = _struct_get(identifiers, "relation_members")
    if isinstance(members, dict):
        src = members.get("source") or members.get("src")
        tgt = members.get("target") or members.get("tgt")
        if src or tgt:
            return src, tgt

    if _struct_get(parser_config, "relation"):
        return "source", "target"

    relations_cfg = (
        _struct_get(
            _struct_get(parser_config, "output", default={}) or {},
            "relations",
            default={},
        )
        or {}
    )
    field_names = {f.get("name") for f in (_struct_get(relations_cfg, "fields", default=[]) or []) if isinstance(f, dict)}
    if "source" in field_names and "target" in field_names:
        return "source", "target"
    return None, None


def _structure_row(
    payload: dict,
    compile_kwd: str,
    doc_id: str,
    chunk_ids: list[str],
    vec: Any,
    kind: str,
    src_field: str | None = None,
    target_field: str | None = None,
    compilation_template_id: str | None = None,
    compilation_template_kind: str | None = None,
) -> dict:
    """Build one ES doc for an extracted entity or relation.

    Args:
        kind: ``"entity"`` or ``"relation"`` — written to ``knowledge_graph_kwd``.
        src_field / target_field: when ``kind == "relation"`` and these field
            names exist on the payload, the resolved values are written to
            ``from_entity_kwd`` / ``to_entity_kwd``.
        compilation_template_id / compilation_template_kind: stamped onto
            every row so the document-structure endpoint can group by
            template id and the UI can render one tab per template. The
            id is stored as a single-element list under
            ``compilation_template_ids`` because the same logical entity
            *could* later be claimed by multiple templates during a
            cross-template merge (rare, but the schema is forward-compat).
    """
    # Only the envelope owns references. Keep identity stable across batches
    # and prevent a model-proposed ID from reappearing in a merged payload.
    payload = {k: v for k, v in payload.items() if k != "source_chunk_ids"}
    content_with_weight = json.dumps(payload, ensure_ascii=False)
    if hasattr(vec, "tolist"):
        vec_list = vec.tolist()
    else:
        vec_list = list(vec)
    doc_id_str = str(doc_id)
    template_id_str = str(compilation_template_id).strip() if compilation_template_id else ""

    description = _struct_payload_description(payload)
    content_ltks, content_sm_ltks = _tokenize_for_search(description)

    # Mix the template id into the stable row id so two templates with the
    # same compile_kwd don't collide on identical payloads (e.g. two
    # different list-kind templates that each extract "headline X").
    row_seed_extras = [template_id_str] if template_id_str else []
    row_id = _stable_row_id(content_with_weight, doc_id_str, *row_seed_extras)

    doc = {
        "content_with_weight": content_with_weight,
        "compile_kwd": compile_kwd,
        "scope_kwd": "doc",
        "knowledge_graph_kwd": kind,
        "doc_id": doc_id_str,
        "source_chunk_ids": list(chunk_ids or []),
        "content_ltks": content_ltks,
        "content_sm_ltks": content_sm_ltks,
        f"q_{len(vec_list)}_vec": vec_list,
        "id": row_id,
        "mention_count_int": _mention_count(payload),
    }
    # The projection does not participate in the stable payload hash.
    if kind == "entity" and (name := _entity_name(payload)):
        doc["name_kwd"] = name.lower()
        aliases = payload.get("aliases")
        if isinstance(aliases, str):
            aliases = [aliases]
        if isinstance(aliases, list):
            doc["entity_names_kwd"] = [item.strip() for item in aliases if isinstance(item, str) and item.strip()]
    if template_id_str:
        doc["compilation_template_ids"] = [template_id_str]
    if compilation_template_kind:
        doc["compilation_template_kind_kwd"] = str(compilation_template_kind)

    if kind == "relation":
        if edge := _struct_graph_relation(payload):
            doc["from_entity_kwd"], doc["to_entity_kwd"] = edge["from"], edge["to"]
        if src_field:
            src_val = payload.get(src_field)
            if src_val is not None and str(src_val).strip():
                doc["from_entity_kwd"] = str(src_val).strip()
        if target_field:
            tgt_val = payload.get(target_field)
            if tgt_val is not None and str(tgt_val).strip():
                doc["to_entity_kwd"] = str(tgt_val).strip()

    return doc


async def _struct_process_batch(
    packed: list[dict],
    batch_idx: int,
    total: int,
    autotype: str,
    parser_config: dict,
    chat_mdl: Any,
    embd_mdl: Any,
    doc_id: str,
    language: str,
    callback: Any,
    semaphore: Any,
    compilation_template_id: str | None = None,
    compilation_template_kind: str | None = None,
    prepared: Row | None = None,
) -> list[Row]:
    """Process one packed batch end-to-end (extract → embed → ES docs).

    ``packed`` is the per-batch shape produced by
    ``_common.build_chunk_batches``: ``[{label, chunk_id, text}, ...]``.
    Each item may refer to a subset of the IDs in this prompt.

    The semaphore (if any) is taken around the entire batch's LLM +
    embedding work to bound peak concurrency.
    """
    if not packed:
        return []

    batch_ids = list(dict.fromkeys(entry["chunk_id"] for entry in packed))
    combined_text = "\n\n".join(_struct_source_segment(entry["chunk_id"], entry["text"]) for entry in packed)

    src_field, target_field = _struct_relation_member_fields(parser_config)

    async def _run() -> list[dict]:
        # For hypergraph, entity extraction MUST complete before edge extraction
        # within the same batch, because the edge prompt's {known_nodes}
        # placeholder is filled from this batch's extracted nodes — see
        # _struct_extract_hypergraph. Parallelism across batches is fine; the
        # two stages within one batch are strictly sequential.
        if prepared is None:
            items, relations = await _struct_extract_hypergraph(combined_text, parser_config, chat_mdl, language)
        else:
            items, relations = prepared["nodes"], prepared["edges"]

        payloads = items + relations
        kinds = ["entity"] * len(items) + ["relation"] * len(relations)
        if not payloads:
            if callback:
                callback((batch_idx + 1) / total, f"{batch_idx + 1}/{total} batches: 0 items")
            return []

        embed_inputs = [_struct_payload_description(p) for p in payloads]
        embeddings = await _struct_embed(embd_mdl, embed_inputs)

        docs = [
            _structure_row(
                payload,
                autotype,
                doc_id,
                payload["source_chunk_ids"] if prepared is not None else _struct_payload_chunk_ids(payload, batch_ids),
                vec,
                kind,
                src_field=src_field,
                target_field=target_field,
                compilation_template_id=compilation_template_id,
                compilation_template_kind=compilation_template_kind,
            )
            for payload, vec, kind in zip(payloads, embeddings, kinds, strict=True)
        ]

        if callback:
            callback((batch_idx + 1) / total, f"{batch_idx + 1}/{total} batches: {len(payloads)} items")

        return docs

    if semaphore is not None:
        async with semaphore:
            return await _run()
    return await _run()


async def compile_prepared_batch(prepared: Row, chunks: list[Row], template: Row, embedding: Any, doc_id: str, language: str) -> list[Row]:
    """Embed the staged extraction only after confirming the indexed source snapshot."""
    config = template["config"]
    packed = [{"chunk_id": chunk["id"], "text": chunk["content_with_weight"]} for chunk in chunks]
    if prepared["sources"] != {entry["chunk_id"]: _stable_row_id(entry["text"]) for entry in packed}:
        raise TaskCanceledException("Semantic compilation source changed")
    return await _struct_process_batch(packed, 0, 1, _struct_infer_type(config), config, None, embedding, doc_id, language, None, None, template["id"], template["kind"], prepared)


async def compile_structure_from_text(
    chunks: list[dict],
    parser_config: Any,
    chat_mdl: Any,
    embd_mdl: Any,
    doc_id: str,
    language: str = "en",
    callback: Any = None,
    max_workers: int = 10,
    compilation_template_id: str | None = None,
) -> list[dict]:
    """Extract list/set/hypergraph structures from text chunks and prepare ES docs.

    Pack adjacent source chunks within the model input budget. Cross-batch
    merging is deferred to the ordered publication stage.

    Args:
        chunks: list of dicts; each must expose ``id`` and ``text`` (a
            ``content_with_weight`` fallback is also accepted).
        parser_config: dict already parsed from ``document.parser_config["knowledge_compilation"]`` or
            the raw JSON string from the database.
        chat_mdl: LLMBundle for chat (used via ``gen_json``).
        embd_mdl: LLMBundle for embeddings (used via ``encode``).
        doc_id: source document id, embedded into every compilation row.
        language: language code for resolving multilingual config strings.
        callback: optional progress callback ``(prog: float, msg: str)``.

    Returns:
        List of storage rows shaped as::

            {
                "content_with_weight": <json>,
                "compile_kwd": "list" | "set" | "hypergraph",
                "doc_id": <doc_id>,
                "source_chunk_ids": [<chunk_id>, ...],
                "q_<dim>_vec": [...],
                "id": <xxhash>,
            }
    """
    if isinstance(parser_config, str):
        try:
            parser_config = json.loads(parser_config)
        except Exception as e:
            logging.exception(f"compile_structure_from_text: invalid parser_config JSON: {e}")
            return []
    if not isinstance(parser_config, dict):
        logging.error("compile_structure_from_text: parser_config must be a dict or JSON string")
        return []

    autotype = _struct_infer_type(parser_config)
    if not _struct_supported_type(parser_config, autotype):
        logging.error(f"compile_structure_from_text: unsupported type '{autotype}'")
        return []

    node_prompt, edge_prompt = _struct_hypergraph_prompts(parser_config, language)
    prompt_overhead = max(num_tokens_from_string(node_prompt), num_tokens_from_string(edge_prompt)) + num_tokens_from_string(_STRUCT_USER_PROMPT)

    # ``kind`` for the row stamp follows the template's ``kind`` field if
    # present (e.g. "timeline", "page_index"); we fall back to the
    # inferred autotype ("list" / "set" / "hypergraph") so legacy
    # configs without a kind still get a sensible label on the UI tab.
    template_kind = parser_config.get("kind") if isinstance(parser_config, dict) else None
    if not isinstance(template_kind, str) or not template_kind.strip():
        template_kind = autotype

    packed_batches, _info = _build_chunk_batches(
        chunks,
        chat_mdl,
        prompt_overhead_tokens=prompt_overhead,
        budget_text=_struct_source_segment,
    )
    if not packed_batches:
        return []

    async def _process_one(batch: list[dict], bi: int, total: int) -> list[dict]:
        # The engine already bounds concurrency through its worker queue.
        return await _struct_process_batch(
            packed=batch,
            batch_idx=bi,
            total=total,
            autotype=autotype,
            parser_config=parser_config,
            chat_mdl=chat_mdl,
            embd_mdl=embd_mdl,
            doc_id=doc_id,
            language=language,
            callback=callback,
            semaphore=None,
            compilation_template_id=compilation_template_id,
            compilation_template_kind=template_kind,
        )

    def _flatten(per_batch: list) -> list[dict]:
        out: list[dict] = []
        for br in per_batch or []:
            if br:
                out.extend(br)
        return out

    return await _run_chunked_pipeline(
        packed_batches,
        process_batch=_process_one,
        aggregate=_flatten,
        max_workers=max_workers,
        callback=callback,
        log_prefix="compile_structure",
    )


# ---------------------------------------------------------------------------
# Structured-knowledge merging: local dedup + ES dedup
# ---------------------------------------------------------------------------
#
# Pipeline (per spec):
#   Phase 1 — Local dedup inside `docs`:
#     - Group by (doc_id, compile_kwd, from_entity_kwd?, to_entity_kwd?).
#     - Within each group, compute pairwise cosine similarity (sklearn) over
#       q_<dim>_vec, and for each pair above ``similarity_threshold`` (0.9 by
#       default) ask the LLM via _struct_merge_pair to decide if they're the
#       same logical item; if yes, collapse in memory (union chunk_ids,
#       regenerate vector + tokens off the merged payload).
#   Phase 2 — ES dedup of the surviving docs:
#     - For each, KNN-search ES with the same filter via MatchDenseExpr; if a
#       top-1 hit comes back above ``similarity_threshold`` and the LLM judges
#       it a duplicate, REPLACE the existing ES doc by its old ``id``
#       (preserving src/target on relations and unioning chunk_ids). Else
#       insert the new doc.
#
# Merge is driven by the user-supplied prompts; a small decision instruction
# is appended so we can branch on the LLM's verdict via gen_json.

MERGE_SYSTEM_PROMPT = """You are an intelligent data merging assistant.
You will merge two JSON objects representing the same entity: Item A (existing) and Item B (incoming).

Merge strategy:
1. Combine information from both items.
2. If fields conflict, use your best judgment to pick the more detailed or recent-looking value.
3. If one item has a null/missing value and the other has data, keep the data.
4. For list fields, combine unique elements from both.
5. Do not invent new information not present in the inputs.
6. Return the result in the exact JSON format of the input items."""

MERGE_USER_PROMPT = """Item A (existing):\n{item_existing}\n\nItem B (incoming):\n{item_incoming}"""

MERGE_DECISION_INSTRUCTION = """First decide whether Item A and Item B refer to the same logical entity (for entities) or the same logical relation (for relations). Use the merge strategy above only if they are the same.

Return ONLY a JSON object with this exact structure (no markdown fences, no commentary):
{
  "duplicated": <true | false>,
  "merged": <merged JSON object using the same keys as the inputs when duplicated=true; otherwise null>
}"""


def _struct_doc_template_id(doc: dict) -> str | None:
    """Pull the (single) compilation_template_id out of an ES row.

    Stored as a list to leave room for future cross-template merges; this
    helper just returns the first non-empty entry, or None.
    """
    raw = doc.get("compilation_template_ids")
    if isinstance(raw, list):
        for v in raw:
            if isinstance(v, str) and v.strip():
                return v.strip()
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _struct_filter_key(doc: dict) -> tuple:
    """Bucket key for dedup candidates. Includes the template id so two
    templates that emit a relation with the same (from, to) endpoints
    don't merge across template boundaries."""
    return (
        doc.get("doc_id"),
        doc.get("compile_kwd"),
        doc.get("knowledge_graph_kwd"),
        doc.get("from_entity_kwd"),
        doc.get("to_entity_kwd"),
        _struct_doc_template_id(doc),
    )


# Backwards-compat aliases for the shared helpers. New code should call
# the ``_common`` versions directly.
_struct_doc_vec = _find_vec_field


def _struct_union_chunk_ids(*chunk_id_lists: Any) -> list:
    """Order-preserving union (compat shim — prefer ``_common.union_ordered``)."""
    normalized = [[chunk_ids] if isinstance(chunk_ids, str) else chunk_ids for chunk_ids in chunk_id_lists]
    return _union_ordered(*normalized)


async def _struct_merge_pair(existing: dict, incoming: dict, chat_mdl: Any) -> dict | None:
    """LLM-judged merge. Returns merged payload dict if duplicate, else None.

    Operates on the payload (parsed ``content_with_weight``), not the ES doc
    envelope. Caller is responsible for re-embedding and rebuilding the doc.
    """
    try:
        existing_payload = json.loads(existing.get("content_with_weight") or "{}")
        incoming_payload = json.loads(incoming.get("content_with_weight") or "{}")
    except Exception:
        logging.exception("merge: failed to parse content_with_weight")
        return None
    if not isinstance(existing_payload, dict) or not isinstance(incoming_payload, dict):
        return None

    user_prompt = MERGE_USER_PROMPT.format(
        item_existing=json.dumps(existing_payload, ensure_ascii=False),
        item_incoming=json.dumps(incoming_payload, ensure_ascii=False),
    )
    system_prompt = MERGE_SYSTEM_PROMPT + "\n\n" + MERGE_DECISION_INSTRUCTION
    if (window := getattr(chat_mdl, "max_length", 0)) and window > 0 and num_tokens_from_string(system_prompt + user_prompt) > int(window * 0.75):
        return None
    res = await _request_json(system_prompt, user_prompt, chat_mdl, gen_conf=knowledge_compile_gen_conf(chat_mdl, {"temperature": 0.0}))
    if not isinstance(res, dict):
        return None
    if res.get("duplicated") is not True:
        return None
    merged = res.get("merged")
    if not isinstance(merged, dict) or not merged:
        return None
    return merged


def _struct_apply_merge_invariants(existing: dict, merged_payload: dict) -> dict:
    """For relations, force the source/target fields back to the existing payload's
    values — from_entity_kwd / to_entity_kwd must not change across a merge.
    """
    if existing.get("knowledge_graph_kwd") != "relation":
        return merged_payload
    try:
        existing_payload = json.loads(existing.get("content_with_weight") or "{}")
    except Exception:
        return merged_payload
    if not isinstance(existing_payload, dict):
        return merged_payload
    for field in ("source", "src", "from", "target", "tgt", "to"):
        if field in existing_payload:
            merged_payload[field] = existing_payload[field]
        else:
            merged_payload.pop(field, None)
    return merged_payload


def _rebuild_structure_row(
    payload: dict,
    base_doc: dict,
    vec: Any,
    chunk_ids: list,
    preserve_id: bool = True,
) -> dict:
    """Rebuild a compilation row from a merged payload using _structure_row, then
    overlay identity fields (id, from_entity_kwd, to_entity_kwd) from base_doc.
    """
    kind = base_doc.get("knowledge_graph_kwd") or "entity"
    src_field = None
    target_field = None
    if kind == "relation":
        try:
            existing_payload = json.loads(base_doc.get("content_with_weight") or "{}")
            if isinstance(existing_payload, dict):
                if "source" in existing_payload and "target" in existing_payload:
                    src_field, target_field = "source", "target"
        except Exception:
            pass

    new_doc = _structure_row(
        payload=payload,
        compile_kwd=base_doc.get("compile_kwd"),
        doc_id=base_doc.get("doc_id"),
        chunk_ids=chunk_ids,
        vec=vec,
        kind=kind,
        src_field=src_field,
        target_field=target_field,
        compilation_template_id=_struct_doc_template_id(base_doc),
        compilation_template_kind=base_doc.get("compilation_template_kind_kwd"),
    )
    if preserve_id and base_doc.get("id"):
        new_doc["id"] = base_doc["id"]
    # The spec forbids changing from_entity_kwd / to_entity_kwd on a merge.
    for kwd in ("from_entity_kwd", "to_entity_kwd"):
        if base_doc.get(kwd):
            new_doc[kwd] = base_doc[kwd]
    return new_doc


def _entity_name(payload: Row) -> str:
    return str(payload.get("name") or payload.get("title") or payload.get("text") or payload.get("term") or "").strip()


def _resolve_alias(name: str, aliases: dict[str, str]) -> str:
    seen: set[str] = set()
    while name in aliases and name not in seen:
        seen.add(name)
        name = aliases[name]
    return name


def _combine_aliases(*maps: dict[str, str]) -> dict[str, str]:
    # A later model decision may select an earlier spelling as canonical.
    # Break a backwards link before adding its reversal.
    result: dict[str, str] = {}
    for mapping in maps:
        for old, new in mapping.items():
            if old == new:
                continue
            if _resolve_alias(new, result) == old:
                result.pop(new, None)
            result[old] = new
    return result


def _record_aliases(aliases: dict[str, str], merged: Row, originals: list[Row]) -> None:
    canonical = _entity_name(merged)
    if not canonical:
        return
    aliases.pop(canonical, None)
    for doc in originals:
        original = _entity_name(_struct_load_payload(doc))
        if original and original != canonical:
            aliases[original] = canonical


async def _rewrite_relations(rows: list[Row], aliases: dict[str, str], embedding: Any) -> list[Row]:
    """Keep the original row IDs while updating the payload, filters, text tokens and vectors."""
    if not aliases:
        return rows
    result = list(rows)
    changes: list[tuple[int, Row, Row]] = []
    for index, doc in enumerate(rows):
        payload = _struct_load_payload(doc)
        base = dict(doc)
        changed = False
        for key, fields in (("from_entity_kwd", ("source", "src", "from")), ("to_entity_kwd", ("target", "tgt", "to"))):
            for field in fields:
                old = str(payload.get(field) or "").strip()
                new = _resolve_alias(old, aliases)
                if old != new:
                    payload[field] = new
                    base[key] = new
                    changed = True
        if changed:
            changes.append((index, base, payload))
    for start in range(0, len(changes), _ES_DEDUP_EMBED_BATCH_SIZE):
        batch = changes[start : start + _ES_DEDUP_EMBED_BATCH_SIZE]
        vectors = await _struct_embed(embedding, [_struct_payload_description(p) for _, _, p in batch])
        for (index, base, payload), vector in zip(batch, vectors, strict=True):
            result[index] = _rebuild_structure_row(payload, base, vector, _struct_union_chunk_ids(base.get("source_chunk_ids")))
    return result


def _candidate_groups(docs: list[Row], threshold: float) -> list[list[Row]]:
    """Independent connected components within the same document, template, type and endpoints."""
    from sklearn.metrics.pairwise import cosine_similarity

    buckets: dict[tuple, list[Row]] = {}
    for doc in docs:
        field, _ = _struct_doc_vec(doc)
        buckets.setdefault((*_struct_filter_key(doc), field), []).append(doc)
    result: list[list[Row]] = []
    for bucket in buckets.values():
        if len(bucket) == 1:
            result.append(bucket)
            continue
        vectors = [_struct_doc_vec(doc)[1] for doc in bucket]
        valid = [i for i, vector in enumerate(vectors) if vector is not None and len(vector)]
        roots = list(range(len(bucket)))

        def find(i: int) -> int:
            while i != roots[i]:
                roots[i] = roots[roots[i]]
                i = roots[i]
            return i

        if len(valid) > 1:
            matrix = cosine_similarity([vectors[i] for i in valid])
            for i, left in enumerate(valid):
                for j in range(i + 1, len(valid)):
                    if matrix[i, j] >= threshold:
                        roots[find(valid[j])] = find(left)
        components: dict[int, list[Row]] = {}
        for i, doc in enumerate(bucket):
            components.setdefault(find(i), []).append(doc)
        result.extend(components.values())
    return result


async def _try_merge_pair(existing: Row, incoming: Row, chat: Any) -> Row | None:
    try:
        merged = await _struct_merge_pair(existing, incoming, chat)
    except TaskCanceledException:
        raise
    except Exception:
        logging.warning("Structure merge decision unavailable, retaining separate items", exc_info=True)
        return None
    if not merged or (existing.get("knowledge_graph_kwd") == "entity" and not _entity_name(merged)):
        return None
    return _struct_apply_merge_invariants(existing, merged)


async def _dedup_component(group: list[Row], chat: Any, embedding: Any, threshold: float) -> tuple[list[Row], dict[str, str]]:
    from core.utils.compilation_store import similarity

    aliases: dict[str, str] = {}
    kept: list[Row] = []
    for incoming in group:
        _, vector = _struct_doc_vec(incoming)
        if not kept or not vector:
            kept.append(incoming)
            continue
        # A previous verdict may have changed a representative's vector.
        scores = [similarity(_struct_doc_vec(row)[1] or [], vector) for row in kept]
        best = max(range(len(scores)), key=scores.__getitem__)
        existing = kept[best]
        if scores[best] < threshold:
            kept.append(incoming)
            continue
        merged = await _try_merge_pair(existing, incoming, chat)
        if merged is None:
            kept.append(incoming)
            continue
        if existing.get("knowledge_graph_kwd") == "entity":
            _record_aliases(aliases, merged, [existing, incoming])
        chunk_ids = _struct_union_chunk_ids(existing.get("source_chunk_ids"), incoming.get("source_chunk_ids"))
        vectors = await _struct_embed(embedding, [_struct_payload_description(merged)])
        kept[best] = _rebuild_structure_row(merged, existing, vectors[0], chunk_ids)
    return kept, aliases


def _combine_identical(docs: list[Row]) -> list[Row]:
    # Stable row IDs intentionally exclude the source chunk. Never lose the
    # earlier citation when the exact same item occurs on another page.
    seen: dict[str, Row] = {}
    for doc in docs:
        old = seen.get(doc["id"])
        if old is None:
            seen[doc["id"]] = doc
        elif _struct_filter_key(old) == _struct_filter_key(doc) and old.get("content_with_weight") == doc.get("content_with_weight"):
            seen[doc["id"]] = {**old, "source_chunk_ids": _struct_union_chunk_ids(old.get("source_chunk_ids"), doc.get("source_chunk_ids"))}
        else:
            raise ValueError("Conflicting structure row identity")
    return list(seen.values())


async def prepare_structure_merge(docs: list[Row], chat: Any, embedding: Any, threshold: float = 0.99) -> tuple[list[Row], dict[str, str]]:
    """Resolve entity aliases before bucketing relations by their corrected endpoints."""
    unique = _combine_identical(docs)
    entities = [doc for doc in unique if doc.get("knowledge_graph_kwd") != "relation"]
    relations = [doc for doc in unique if doc.get("knowledge_graph_kwd") == "relation"]
    aliases: dict[str, str] = {}
    result: list[Row] = []

    async def dedup(group: list[Row]) -> tuple[list[Row], dict[str, str]]:
        return await _dedup_component(group, chat, embedding, threshold)

    for rows in (entities, relations):
        if rows is relations:
            rows = await _rewrite_relations(rows, aliases, embedding)
        results = await bounded_map(_candidate_groups(rows, threshold), _LOCAL_DEDUP_GROUP_CONCURRENCY, dedup)
        for kept, changes in results:
            result.extend(kept)
            aliases.update(changes)
    return result, aliases


def _scope(doc: Row) -> tuple[str, str, str]:
    return doc["doc_id"], doc["compile_kwd"], _struct_doc_template_id(doc) or ""


def _scope_filter(scope: tuple[str, str, str], kinds: list[str]) -> Row:
    doc_id, compile_kwd, template = scope
    condition: Row = {"doc_id": [doc_id], "compile_kwd": [compile_kwd], "knowledge_graph_kwd": kinds}
    if template:
        condition["compilation_template_ids"] = [template]
    return condition


def _read_scope(scope: tuple[str, str, str], kinds: list[str], kb: str) -> list[Row]:
    """Read the complete scoped workspace, including runs larger than a result window."""
    from common.doc_store.doc_store_base import OrderByExpr
    from core.utils.compilation_store import current_store

    store = current_store()
    condition = _scope_filter(scope, kinds)
    rows: list[Row] = []
    while True:
        page = store.search([], [], condition, [], OrderByExpr(), len(rows), 1000, kb, [kb])
        rows.extend(page)
        if len(page) < 1000:
            # An untagged legacy graph belongs only to untagged rows.
            return rows if scope[2] else [row for row in rows if not _struct_doc_template_id(row)]


def _index_candidate(doc: Row, kb: str, threshold: float) -> Row | None:
    from common.doc_store.doc_store_base import MatchDenseExpr, OrderByExpr
    from core.utils.compilation_store import current_store

    store = current_store()
    old = store.get(doc["id"], kb, [kb])
    if old is not None:
        if _struct_filter_key(old) != _struct_filter_key(doc):
            raise ValueError("Conflicting structure row identity")
        return old
    field, vector = _struct_doc_vec(doc)
    if not field or not vector:
        return None
    condition = _scope_filter(_scope(doc), [doc["knowledge_graph_kwd"]])
    for endpoint in ("from_entity_kwd", "to_entity_kwd"):
        if doc.get(endpoint):
            condition[endpoint] = [doc[endpoint]]
    query = MatchDenseExpr(field, list(vector), "float", "cosine", 1, {"similarity": threshold})
    matches = store.search([], [], condition, [query], OrderByExpr(), 0, 1, kb, [kb])
    if not matches:
        return None
    candidate = {k: v for k, v in matches[0].items() if k != "_score"}
    if not candidate or _struct_filter_key(candidate) != _struct_filter_key(doc):
        raise ValueError("Structure candidate outside the active scope")
    return candidate


_GROUP_PROMPT = """Review independent groups. Compare each incoming item only with its own existing item.
For each group return the indices of duplicates, plus one merged object containing only the existing item
and its confirmed duplicates. Keep identifiers within their own group. Return JSON only, shaped like
{"groups":[{"group_id":"0","duplicate_indices":[0,2],"merged":{"name":"example"}}]}.
If no duplicates were found, use an empty list and null for merged."""


async def _judge_group_batch(groups: list[tuple[Row, list[Row]]], chat: Any) -> list[tuple[list[int], Row | None]]:
    """Only a valid positive decision can remove a distinct incoming item."""
    if len(groups) == 1 and len(groups[0][1]) == 1:
        old, docs = groups[0]
        merged = await _try_merge_pair(old, docs[0], chat)
        return [([0], merged) if merged else ([], None)]

    payload = [
        {"group_id": str(i), "existing": _struct_load_payload(old), "incoming": [{"index": j, "item": _struct_load_payload(doc)} for j, doc in enumerate(docs)]} for i, (old, docs) in enumerate(groups)
    ]
    system, prompt = MERGE_SYSTEM_PROMPT + "\n" + _GROUP_PROMPT, json.dumps(payload, ensure_ascii=False)
    # Never accept a decision made against a truncated group. Split batches
    # first and leave an oversized individual decision as separate rows.
    if (window := getattr(chat, "max_length", 0)) and window > 0 and num_tokens_from_string(system + prompt) > int(window * 0.75):
        if len(groups) > 1:
            middle = len(groups) // 2
            return await _judge_group_batch(groups[:middle], chat) + await _judge_group_batch(groups[middle:], chat)
        return [([], None)]
    try:
        response = await _request_json(system, prompt, chat, gen_conf=knowledge_compile_gen_conf(chat, {"temperature": 0.0}))
    except TaskCanceledException:
        raise
    except Exception:
        logging.warning("Structure group decision unavailable, retaining separate items", exc_info=True)
        response = None
    raw = response.get("groups") if isinstance(response, dict) else None
    result: list[tuple[list[int], Row | None]] = []
    for i, (old, docs) in enumerate(groups):
        decisions = [r for r in raw if isinstance(r, dict) and r.get("group_id") == str(i)] if isinstance(raw, list) else []
        entry = decisions[0] if len(decisions) == 1 else {}
        indices, merged = entry.get("duplicate_indices"), entry.get("merged")
        if (
            not isinstance(indices, list)
            or not indices
            or any(type(j) is not int or not 0 <= j < len(docs) for j in indices)
            or len(indices) != len(set(indices))
            or not isinstance(merged, dict)
            or not merged
            or (old.get("knowledge_graph_kwd") == "entity" and not _entity_name(merged))
        ):
            result.append(([], None))
            continue
        result.append((sorted(set(indices)), _struct_apply_merge_invariants(old, merged)))
    return result


def _merge_limits(chat: Any) -> tuple[int, int]:
    """Token budgets for one judgment batch, including the estimated reply."""
    config = getattr(chat, "model_config", None)
    window = config.get("max_tokens") if isinstance(config, dict) and "max_tokens" in config else getattr(chat, "max_length", None)
    if type(window) is not int or window < 5:
        return 0, 0
    output = knowledge_compile_gen_conf(chat).get("max_completion_tokens")
    return window // 5, output // 5 if type(output) is int and output > 0 else 0


def _merge_batches(groups: dict[str, list[Row]], survivors: dict[str, Row], chat: Any) -> list[list[tuple[Row, list[Row]]]]:
    """Schedule each survivor once per round; consume pending rows in source order."""
    total_limit, output_limit = _merge_limits(chat)
    batches: list[list[tuple[Row, list[Row]]]] = []
    batch: list[tuple[Row, list[Row]]] = []
    width = total = output = 0
    for key, group in groups.items():
        old = survivors[key]
        left = num_tokens_from_string(old["content_with_weight"])
        selected: list[Row] = []
        for incoming in group:
            right = num_tokens_from_string(incoming["content_with_weight"])
            answer = max(left, right)
            cost = left + right + answer
            if width and (width >= _ES_DEDUP_LLM_BATCH_SIZE or (total_limit and total + cost > total_limit) or (output_limit and output + answer > output_limit)):
                if selected:
                    # Later candidates must be compared against the updated survivor.
                    break
                batches.append(batch)
                batch = []
                width = total = output = 0
            selected.append(incoming)
            total += cost
            output += answer
            width += 1
        if selected:
            batch.append((old, selected))
            del group[: len(selected)]
    if batch:
        batches.append(batch)
    return batches


async def _merge_index_groups(rows: list[Row], chat: Any, embedding: Any, kb: str, threshold: float, check: Callable[[], None]) -> tuple[list[Row], int, dict[str, str]]:
    """Read one snapshot, judge by survivor ID and advance each survivor once per round."""

    async def lookup(row: Row) -> Row | None:
        check()
        return await _finish_native(thread_pool_exec(_index_candidate, row, kb, threshold))

    candidates = await bounded_map(rows, _ES_DEDUP_KNN_CONCURRENCY, lookup)
    check()
    groups: dict[str, list[Row]] = {}
    survivors: dict[str, Row] = {}
    changes: dict[str, Row] = {}
    aliases: dict[str, str] = {}
    separate: set[str] = set()
    for row, old in zip(rows, candidates, strict=True):
        if old is None:
            separate.add(row["id"])
            continue
        key = old["id"]
        survivor = survivors.setdefault(key, dict(old))
        if row["id"] == key:
            # Stable identity already accounts for this item. Its payload
            # may have been enriched by a previous batch. Preserve that work.
            survivor["source_chunk_ids"] = _struct_union_chunk_ids(survivor.get("source_chunk_ids"), row.get("source_chunk_ids"))
            changes[key] = survivor
        else:
            groups.setdefault(key, []).append(row)

    async def judge(batch: list[tuple[Row, list[Row]]]) -> list[tuple[list[int], Row | None]]:
        check()
        return await _judge_group_batch(batch, chat)

    reembed: dict[str, Row] = {}
    while any(groups.values()):
        check()
        batches = _merge_batches(groups, survivors, chat)
        results = await bounded_map(batches, _ES_DEDUP_LLM_CONCURRENCY, judge)
        check()
        for batch, decisions in zip(batches, results, strict=True):
            for (old, docs), (duplicates, merged) in zip(batch, decisions, strict=True):
                separate.update(doc["id"] for i, doc in enumerate(docs) if i not in duplicates)
                if not merged:
                    continue
                accepted = [docs[i] for i in duplicates]
                if old["knowledge_graph_kwd"] == "entity":
                    _record_aliases(aliases, merged, [old, *accepted])
                old["content_with_weight"] = json.dumps(merged, ensure_ascii=False)
                old["source_chunk_ids"] = _struct_union_chunk_ids(old.get("source_chunk_ids"), *(doc.get("source_chunk_ids") for doc in accepted))
                reembed[old["id"]] = merged
    merged_ids = list(reembed)
    for start in range(0, len(merged_ids), _ES_DEDUP_EMBED_BATCH_SIZE):
        check()
        keys = merged_ids[start : start + _ES_DEDUP_EMBED_BATCH_SIZE]
        vectors = await _struct_embed(embedding, [_struct_payload_description(reembed[key]) for key in keys])
        for key, vector in zip(keys, vectors, strict=True):
            old = survivors[key]
            changes[key] = _rebuild_structure_row(reembed[key], old, vector, old["source_chunk_ids"])
    writes = [row for row in rows if row["id"] in separate]
    writes.extend(changes.values())
    return writes, len(changes), aliases


def _stage_rows(rows: list[Row], kb: str, check: Callable[[], None]) -> None:
    from core.utils.compilation_store import current_store

    store = current_store()
    for start in range(0, len(rows), _ES_DEDUP_INSERT_BATCH_SIZE):
        check()
        batch = rows[start : start + _ES_DEDUP_INSERT_BATCH_SIZE]
        if store.insert(batch, kb, kb) != []:
            raise RuntimeError("Structure workspace write failed")


def _struct_graph_row_id(
    doc_id: str,
    compile_kwd: str,
    compilation_template_id: str | None = None,
) -> str:
    """Stable id per (doc, compile_kwd, template). Without the template
    suffix, two templates sharing a compile_kwd (e.g. both ``list``)
    would overwrite each other's per-doc graph JSON row."""
    tpl_part = compilation_template_id or ""
    return xxhash.xxh64(
        f"{doc_id}:structure_graph:{compile_kwd}:{tpl_part}".encode(
            "utf-8",
            "surrogatepass",
        ),
    ).hexdigest()


async def _struct_rebuild_graph_json(
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    compile_kwd: str,
    compilation_template_id: str | None = None,
) -> dict:
    rows = _read_scope((doc_id, compile_kwd, compilation_template_id or ""), ["entity", "relation"], kb_id)
    entities: list[dict] = []
    relations: list[dict] = []
    for row in rows:
        payload = _struct_load_payload(row)
        if row.get("knowledge_graph_kwd") == "relation":
            relation = _struct_graph_relation({**payload, "source": row.get("from_entity_kwd") or payload.get("source"), "target": row.get("to_entity_kwd") or payload.get("target")})
            if relation:
                relations.append(relation)
        else:
            entity = _struct_graph_entity(payload, row.get("source_chunk_ids"))
            if entity:
                entities.append(entity)

    return {
        "entities": _struct_merge_graph_entities(entities),
        "relations": relations,
    }


async def cleanup_timeline_isolated_entities(
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    compilation_template_id: str | None = None,
) -> int:
    """Prune timeline entities only after all relations for this template have been merged."""
    from core.utils.compilation_store import current_store

    store = current_store()
    if store.tenant_id != tenant_id or store.kb_id != kb_id:
        raise PermissionError("Timeline workspace scope mismatch")
    rows = _read_scope((doc_id, "timeline", compilation_template_id or ""), ["entity", "relation"], kb_id)
    connected_names: set[str] = set()
    for row in rows:
        edge = _chain_extract_edge(row)
        if edge:
            connected_names.update(name.casefold() for name in edge)
    orphan_ids = [row["id"] for row in rows if row["knowledge_graph_kwd"] == "entity" and _entity_name(_struct_load_payload(row)).casefold() not in connected_names]
    if orphan_ids and store.delete({"id": orphan_ids}, kb_id, kb_id) != len(orphan_ids):
        raise RuntimeError("Incomplete timeline entity cleanup")

    # Even a timeline with no relations needs to replace its last nonempty graph.
    await rebuild_structure_graph_json(tenant_id, kb_id, doc_id, "timeline", compilation_template_id)
    return len(orphan_ids)


async def _struct_upsert_graph_json(
    graph: dict,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    compile_kwd: str,
    compilation_template_id: str | None = None,
) -> None:
    from core.utils.compilation_store import current_store

    store = current_store()
    index = kb_id
    row_id = _struct_graph_row_id(doc_id, compile_kwd, compilation_template_id)
    row = {
        "id": row_id,
        "content_with_weight": json.dumps(graph, ensure_ascii=False),
        "compile_kwd": compile_kwd,
        "knowledge_graph_kwd": "graph",
        "doc_id": doc_id,
        "kb_id": kb_id,
        "available_int": 0,
    }
    if compilation_template_id:
        row["compilation_template_ids"] = [compilation_template_id]
    if store.tenant_id != tenant_id or store.insert([row], index, kb_id) != []:
        raise RuntimeError("Structure graph write failed")


async def _struct_upsert_tree_graph_rows(graph: Row, tenant_id: str, kb_id: str, doc_id: str, embedding_model: Any, compilation_template_id: str) -> None:
    """Stage searchable nodes and child links alongside the tree discovery row."""
    from core.utils.compilation_store import current_store

    store = current_store()
    if store.tenant_id != tenant_id or store.kb_id != kb_id:
        raise PermissionError("Invalid tree workspace")
    payloads = [(item, "entity") for item in graph["entities"]] + [(item, "relation") for item in graph["relations"]]
    if not payloads:
        raise ValueError("Empty tree graph")
    vectors = await _struct_embed(embedding_model, [_struct_payload_description(payload) for payload, _ in payloads])
    rows = [
        _structure_row(
            payload,
            "tree",
            doc_id,
            payload.get("source_chunk_ids", []) if kind == "entity" else [],
            vector,
            kind,
            src_field="from" if kind == "relation" else None,
            target_field="to" if kind == "relation" else None,
            compilation_template_id=compilation_template_id,
            compilation_template_kind="tree",
        )
        for (payload, kind), vector in zip(payloads, vectors, strict=True)
    ]
    # Publication replaces this document's previous generation atomically.
    # Never delete from the live index while the new graph is being built.
    if store.insert(rows, kb_id, kb_id):
        raise RuntimeError("Tree graph workspace write failed")


async def rebuild_structure_graph_json(
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    compile_kwd: str,
    compilation_template_id: str | None = None,
) -> dict:
    """Rebuild and persist the compact document-scoped structure graph,
    scoped to one (doc, compile_kwd, template_id) triple."""
    graph = await _struct_rebuild_graph_json(
        tenant_id,
        kb_id,
        doc_id,
        compile_kwd,
        compilation_template_id,
    )
    await _struct_upsert_graph_json(
        graph,
        tenant_id,
        kb_id,
        doc_id,
        compile_kwd,
        compilation_template_id,
    )
    return graph


# ---------------------------------------------------------------------------
# Chain-shape validation for ``list`` / ``timeline`` kinds.
#
# Both kinds model a strict linear chain of entities (one predecessor,
# one successor, no cycles). The per-chunk extractor is happy to emit
# branches / cycles when the source text supports multiple readings, so
# we validate the relation set post-extraction and ask the LLM to pick
# the correct chain out of the offenders. On any failure (timeout,
# exception, malformed LLM output) the validator returns the input
# untouched — correction is best-effort.
# ---------------------------------------------------------------------------

# Kinds whose relations must form a strict linear chain.
CHAIN_KINDS: tuple[str, ...] = ("list", "timeline")

# Max source-chunk text length passed to the LLM in the correction prompt.
_CHAIN_CORRECTION_MAX_CHUNK_CHARS = 8196
_CHAIN_CORRECTION_MAX_CHUNKS = 12


CHAIN_CORRECTION_PROMPT = """You are correcting an extracted {kind}-kind structure.

Constraint: the relations must form a strict linear chain — every entity has
at most one predecessor and at most one successor, and there must be no
cycle. The relations below were flagged by an automated detector as
violating this constraint. Each one carries the issue that was detected.

Bad relations (review and keep only those supported by the source text):
{bad_relations_json}

Source chunks the relations were extracted from:
{source_chunks_text}

Your task: from the bad relations above, pick the subset that should be
kept. Drop the rest. Do not invent new relations. Use only ``from`` and
``to`` slugs that appear verbatim in the bad-relations list. The result
must satisfy the strict-chain constraint.

Return ONLY a JSON object with this exact shape (no markdown fences, no
commentary):
{{
  "keep": [
    {{"from": "<slug>", "to": "<slug>"}},
    ...
  ]
}}
"""


def _chain_extract_edge(doc: dict) -> tuple[str, str] | None:
    """Return ``(from_slug, to_slug)`` for a relation doc, or None."""
    if doc.get("knowledge_graph_kwd") != "relation":
        return None
    src = doc.get("from_entity_kwd")
    tgt = doc.get("to_entity_kwd")
    if isinstance(src, str) and isinstance(tgt, str) and src.strip() and tgt.strip():
        return src.strip(), tgt.strip()
    # Fallback: parse the payload — older relation docs may not have the
    # *_entity_kwd columns set if the upstream extractor was permissive.
    try:
        payload = json.loads(doc.get("content_with_weight") or "{}")
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    for src_key, tgt_key in (("source", "target"), ("from", "to"), ("src", "tgt")):
        s = payload.get(src_key)
        t = payload.get(tgt_key)
        if isinstance(s, str) and isinstance(t, str) and s.strip() and t.strip():
            return s.strip(), t.strip()
    return None


def _chain_detect_violations(
    edges: list[tuple[str, str]],
) -> dict[tuple[str, str], list[str]]:
    """Walk the edge list once and return ``{edge: [issue_strings]}`` for
    every edge involved in any of:

    * **self-loop** — ``from == to``.
    * **fan-out** — multiple edges share the same ``from``.
    * **fan-in** — multiple edges share the same ``to``.
    * **cycle** — the edge participates in a directed cycle (size ≥ 2).

    Edges with no issues are simply absent from the result dict.
    """
    issues: dict[tuple[str, str], list[str]] = {}

    def _add(edge: tuple[str, str], reason: str) -> None:
        issues.setdefault(edge, []).append(reason)

    # Self-loops + degree counts.
    out_groups: dict[str, list[tuple[str, str]]] = {}
    in_groups: dict[str, list[tuple[str, str]]] = {}
    for e in edges:
        if e[0] == e[1]:
            _add(e, "self-loop")
        out_groups.setdefault(e[0], []).append(e)
        in_groups.setdefault(e[1], []).append(e)

    for node, group in out_groups.items():
        if len(group) > 1:
            siblings = sorted({g[1] for g in group})
            reason = f"fan-out from '{node}' (also points to {siblings})"
            for e in group:
                _add(e, reason)
    for node, group in in_groups.items():
        if len(group) > 1:
            siblings = sorted({g[0] for g in group})
            reason = f"fan-in to '{node}' (also reached from {siblings})"
            for e in group:
                _add(e, reason)

    # Cycle detection — Tarjan SCC. Any SCC of size ≥ 2 is a cycle; any
    # self-loop already caught above is its own size-1 SCC and is
    # excluded here.
    adj: dict[str, list[str]] = {}
    nodes: set[str] = set()
    for src, tgt in edges:
        nodes.add(src)
        nodes.add(tgt)
        adj.setdefault(src, []).append(tgt)

    index_counter = [0]
    stack: list[str] = []
    on_stack: set[str] = set()
    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[set[str]] = []

    def _strongconnect(v: str) -> None:
        index[v] = index_counter[0]
        lowlink[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in index:
                _strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], index[w])
        if lowlink[v] == index[v]:
            comp: set[str] = set()
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.add(w)
                if w == v:
                    break
            if len(comp) >= 2:
                sccs.append(comp)

    for n in nodes:
        if n not in index:
            try:
                _strongconnect(n)
            except RecursionError:
                # Pathologically deep relation graphs — skip cycle
                # detection rather than crashing the whole flush.
                logging.warning("chain validate: cycle detection hit recursion limit")
                break

    for comp in sccs:
        for src, tgt in edges:
            if src in comp and tgt in comp:
                _add((src, tgt), f"cycle within {sorted(comp)}")

    return issues


def _chain_gather_chunk_text(
    bad_docs: list[dict],
    chunks_by_id: dict[str, str],
) -> list[tuple[str, str]]:
    """Collect (chunk_id, text) pairs for the LLM prompt — deduplicated,
    capped at ``_CHAIN_CORRECTION_MAX_CHUNKS`` chunks, each trimmed to
    ``_CHAIN_CORRECTION_MAX_CHUNK_CHARS`` characters."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for doc in bad_docs:
        for cid in doc.get("source_chunk_ids") or []:
            if not isinstance(cid, str) or cid in seen:
                continue
            seen.add(cid)
            text = chunks_by_id.get(cid)
            if not isinstance(text, str) or not text.strip():
                continue
            out.append((cid, text[:_CHAIN_CORRECTION_MAX_CHUNK_CHARS]))
            if len(out) >= _CHAIN_CORRECTION_MAX_CHUNKS:
                return out
    return out


async def validate_and_correct_chain(
    docs: list[dict],
    chunks_by_id: dict[str, str],
    chat_mdl: Any,
    kind: str,
    callback: Any = None,
) -> list[dict]:
    """Ensure the chain-shape constraint on ``docs`` (a flush-time mixed
    list of entity and relation docs). On finding a violation we ask the
    LLM to pick the subset of the offending relations that should be
    kept; the dropped offenders are removed from the returned list.

    Best-effort: any exception during detection or LLM call results in
    ``docs`` being returned verbatim, so a misbehaving model can never
    block the merge phase. Callers are still responsible for wrapping
    the call in their own timeout if they want a hard wall.
    """
    if not docs or kind not in CHAIN_KINDS:
        return docs

    try:
        # Bucket: relations keyed by edge for later removal.
        edge_to_docs: dict[tuple[str, str], list[dict]] = {}
        all_edges: list[tuple[str, str]] = []
        for d in docs:
            e = _chain_extract_edge(d)
            if e is None:
                continue
            edge_to_docs.setdefault(e, []).append(d)
            all_edges.append(e)

        violations = _chain_detect_violations(all_edges)
        if not violations:
            return docs

        bad_edges = list(violations.keys())
        bad_docs: list[dict] = []
        for e in bad_edges:
            bad_docs.extend(edge_to_docs.get(e, ()))

        bad_relations_repr = [{"from": e[0], "to": e[1], "issue": "; ".join(reasons)} for e, reasons in violations.items()]
        chunk_pairs = _chain_gather_chunk_text(bad_docs, chunks_by_id)
        source_chunks_text = "\n\n".join(f"[{cid}]\n{text}" for cid, text in chunk_pairs) or "(no source chunks available)"
        prompt = CHAIN_CORRECTION_PROMPT.format(
            kind=kind,
            bad_relations_json=json.dumps(bad_relations_repr, ensure_ascii=False),
            source_chunks_text=source_chunks_text,
        )
        if callable(callback):
            try:
                callback(msg=f"chain validation: {len(bad_edges)} flagged for LLM correction")
            except TaskCanceledException:
                raise
            except Exception:
                pass

        res = await _request_json(
            "You correct extracted graph relations to satisfy a strict-chain constraint.",
            prompt,
            chat_mdl,
            gen_conf=knowledge_compile_gen_conf(chat_mdl, {"temperature": 0.0}),
        )
    except TaskCanceledException:
        raise
    except Exception:
        logging.exception("chain validate: detection / LLM call failed; skipping correction")
        return docs

    if not isinstance(res, dict):
        return docs
    keep_raw = res.get("keep")
    if not isinstance(keep_raw, list):
        return docs

    bad_edge_set = set(bad_edges)
    keep_set: set[tuple[str, str]] = set()
    for item in keep_raw:
        if not isinstance(item, dict):
            continue
        s = item.get("from")
        t = item.get("to")
        if not isinstance(s, str) or not isinstance(t, str):
            continue
        edge = (s.strip(), t.strip())
        # Reject anything that wasn't in the bad set — we don't invent
        # new relations and we don't allow the LLM to "rescue" a
        # never-extracted edge.
        if edge in bad_edge_set:
            keep_set.add(edge)

    if keep_set == bad_edge_set:
        # LLM kept everything → no correction applied.
        return docs

    # Drop the bad-edge docs that the LLM didn't keep.
    dropped_doc_ids: set[str] = set()
    for edge in bad_edge_set - keep_set:
        for d in edge_to_docs.get(edge, ()):
            did = d.get("id")
            if isinstance(did, str):
                dropped_doc_ids.add(did)

    if not dropped_doc_ids:
        return docs

    corrected = [d for d in docs if d.get("id") not in dropped_doc_ids]
    if callable(callback):
        try:
            callback(msg=f"chain validation: dropped {len(dropped_doc_ids)} of {len(bad_edges)} flagged relation(s)")
        except Exception:
            pass
    return corrected


async def merge_compiled_structures(
    docs: list[Row],
    chat_mdl: Any,
    embd_mdl: Any,
    tenant_id: str,
    kb_id: str,
    similarity_threshold: float = 0.99,
    compilation_template_id: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    *,
    local_aliases: dict[str, str] | None = None,
    prior_aliases: dict[str, str] | None = None,
) -> dict[str, int]:
    """Merge against the active workspace. Publish only complete generations.

    The runner prepares each flush in parallel. Direct callers can also pass
    raw rows, which are grouped by source and template before local merging.
    An existing relation rewritten as a side effect does not consume an input.
    """
    from core.utils.compilation_store import current_store

    stats = {"inserted": 0, "updated": 0, "duplicates_dropped": 0, "graphs": 0}
    if not docs:
        return stats

    def check() -> None:
        if cancel_check and cancel_check():
            raise TaskCanceledException("Structure merge cancelled")

    check()
    store = current_store()
    if (store.tenant_id, store.kb_id) != (tenant_id, kb_id):
        raise PermissionError("Structure merge outside the active workspace")
    scopes: dict[tuple[str, str, str], list[Row]] = {}
    for doc in docs:
        if compilation_template_id and not _struct_doc_template_id(doc):
            doc = {**doc, "compilation_template_ids": [compilation_template_id]}
        if compilation_template_id and _struct_doc_template_id(doc) != compilation_template_id:
            raise ValueError("Mismatched structure template")
        if doc.get("knowledge_graph_kwd") not in {"entity", "relation"}:
            raise ValueError("Invalid structure kind")
        scopes.setdefault(_scope(doc), []).append(doc)
    if len(scopes) > 1 and (local_aliases is not None or prior_aliases is not None):
        raise ValueError("Structure aliases require one source and template")
    for scope, batch in scopes.items():
        check()
        if local_aliases is None:
            prepared, aliases = await prepare_structure_merge(batch, chat_mdl, embd_mdl, similarity_threshold)
        else:
            prepared, aliases = batch, local_aliases
        entities = [row for row in prepared if row["knowledge_graph_kwd"] == "entity"]
        relations = [row for row in prepared if row["knowledge_graph_kwd"] == "relation"]
        writes, updated, changes = await _merge_index_groups(entities, chat_mdl, embd_mdl, kb_id, similarity_threshold, check)
        _stage_rows(writes, kb_id, check)
        resolved = _combine_aliases(prior_aliases or {}, aliases, changes)
        if aliases or changes:
            # The canonical name can change in a later flush. Repair previous
            # edges before querying by the rewritten incoming endpoints.
            existing = _read_scope(scope, ["relation"], kb_id)
            rewritten = await _rewrite_relations(existing, resolved, embd_mdl)
            _stage_rows([new for old, new in zip(existing, rewritten, strict=True) if old is not new], kb_id, check)
        relations = await _rewrite_relations(relations, resolved, embd_mdl)
        edges, edges_updated, _ = await _merge_index_groups(relations, chat_mdl, embd_mdl, kb_id, similarity_threshold, check)
        _stage_rows(edges, kb_id, check)
        check()
        source, kind, template = scope
        await rebuild_structure_graph_json(tenant_id, kb_id, source, kind, compilation_template_id=template or None)
        check()
        if prior_aliases is not None:
            prior_aliases.clear()
            prior_aliases.update(resolved)
        count_written = len(writes) + len(edges)
        stats["updated"] += updated + edges_updated
        stats["inserted"] += count_written - updated - edges_updated
        stats["duplicates_dropped"] += len(batch) - count_written
        stats["graphs"] += 1
    return stats


__all__ = [
    "cleanup_timeline_isolated_entities",
    "compile_structure_from_text",
    "merge_compiled_structures",
    "rebuild_structure_graph_json",
]
